"""The apply pipeline.

Order is load-bearing (spec 4.5):
    validate -> back up -> write MESSAGE.md -> write config.json
             -> restart -> probe

A write failure reverts MESSAGE.md, restores the config backup, and re-raises
the original error — a rollback failure is swallowed rather than masking it.
A restart failure does NOT roll back: the config change is legitimately on
disk, so report running=false plus the log tail and let the operator decide.
"""

from __future__ import annotations

import json
import re
import time

from .hosts import _sq
from . import adapters, message, paths, services, validate as validate_mod

BACKUP_KEEP = 5

# \A/\Z, not ^/$: $ tolerates a trailing newline and \d matches Unicode
# digits — either would let a name past the guard that a bare filesystem
# write would then choke on.
_BACKUP_RE = re.compile(r"\Aconfig\.json\.[0-9]+\.bak\Z")


def _load_raw(host, platform: str) -> dict:
    # Deliberately json.loads on the raw bytes — NOT the repos' config_loader,
    # which would resolve ${ENV_VAR} and bake secrets in on write-back.
    return json.loads(host.read(paths.config_path(platform, host.name)).decode("utf-8"))


def _dump(cfg: dict) -> bytes:
    return (json.dumps(cfg, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


RUNNER_FILE = "logs/runner.json"


def runner_info(host, platform: str) -> dict:
    """What the automation on this host can do, from the file it writes at
    startup. An automation that predates it reports no features."""
    try:
        info = json.loads(host.read(f"{paths.repo_path(platform, host.name)}/{RUNNER_FILE}").decode("utf-8"))
        return {"version": int(info.get("version", 1)), "features": list(info.get("features") or []),
                "started_at": info.get("started_at")}
    except (OSError, ValueError, TypeError, AttributeError):
        return {"version": 1, "features": [], "started_at": None}


def read_state(host, platform: str) -> dict:
    raw = _load_raw(host, platform)
    model = adapters.normalize(platform, raw)

    stray: list[int] = []
    try:
        message_bytes = host.read(paths.message_path(platform, host.name))
        text, image_paths = message.parse(message_bytes)
        variants = message.parse_variants(message_bytes)
        stray = message.stray_headings(message_bytes)
    except (IOError, ValueError):
        first = raw.get("schedule", [{}])[0] if raw.get("schedule") else {}
        text = first.get("message", "")
        image_paths = first.get("image_paths") or ([first["image_path"]] if first.get("image_path") else [])
        variants = []

    model["message"] = {"text": text, "image_paths": image_paths, "variants": variants}
    model["seen_ids"] = [r["id"] for r in model["recipients"]]
    model["runner"] = runner_info(host, platform)
    model["stray_headings"] = stray
    model["platform"] = platform
    model["host"] = host.name
    model["service"] = {"running": services.status(host, platform)}
    return model


def backups(host, platform: str) -> list[str]:
    names = [n for n in host.listdir(paths.repo_path(platform, host.name)) if _BACKUP_RE.match(n)]
    return sorted(names, reverse=True)


def _prune(host, platform: str) -> None:
    repo = paths.repo_path(platform, host.name)
    for name in backups(host, platform)[BACKUP_KEEP:]:
        # ponytail: rc ignored — a stray old backup left behind on a failed
        # rm is harmless and shouldn't fail an apply that already succeeded.
        host.run(f"rm -f {_sq(f'{repo}/{name}')}")


def restore(host, platform: str, name: str) -> None:
    if not _BACKUP_RE.match(name):
        raise ValueError("not a backup name")
    repo = paths.repo_path(platform, host.name)
    host.write(paths.config_path(platform, host.name), host.read(f"{repo}/{name}"))


def _image_exists(host, platform: str):
    repo = paths.repo_path(platform, host.name)

    def check(path: str) -> bool:
        full = path if path.startswith("/") else f"{repo}/{path}"
        return host.exists(full)

    return check


def backup_model(host, platform: str, name: str) -> dict:
    """A backup's schedule/recipients/threshold, for diffing against the
    current config. normalize() never carries slot message text, so a backup
    diff cannot leak the message."""
    if not _BACKUP_RE.match(name):
        raise ValueError("not a backup name")
    repo = paths.repo_path(platform, host.name)
    return adapters.normalize(platform, json.loads(host.read(f"{repo}/{name}").decode("utf-8")))


def current_model(host, platform: str) -> dict:
    return adapters.normalize(platform, _load_raw(host, platform))


def _keep_added_since_load(host, platform: str, model: dict, raw: dict) -> None:
    """The automation adds groups you join to config.json by itself. One it
    added after this page loaded isn't in the model, and that isn't you
    removing it, so it stays."""
    if "seen_ids" not in model or model.get("host") != host.name:
        return
    known = {str(i) for i in model["seen_ids"]} | {str(r["id"]) for r in model["recipients"]}
    model["recipients"] += [r for r in adapters.normalize(platform, raw)["recipients"] if str(r["id"]) not in known]


def apply(host, platform: str, model: dict, restart: bool = True) -> dict:
    features = set(runner_info(host, platform)["features"])
    errors = validate_mod.validate(platform, model, _image_exists(host, platform), features)
    if errors:
        return {"ok": False, "running": services.status(host, platform),
                "errors": errors, "log_tail": ""}

    raw_bytes = host.read(paths.config_path(platform, host.name))
    raw = json.loads(raw_bytes.decode("utf-8"))
    _keep_added_since_load(host, platform, model, raw)
    updated = adapters.denormalize(platform, model, raw)
    variants = model["message"].get("variants") or []
    updated = message.stamp(updated, model["message"]["text"], model["message"]["image_paths"], variants)

    repo = paths.repo_path(platform, host.name)
    message_file = paths.message_path(platform, host.name)

    # time_ns, not time(): two applies inside one second must not share a name.
    # Back up the exact bytes read from disk, not a re-dump of the parsed
    # object — re-dumping would change the backup's formatting on restore.
    backup_name = f"config.json.{time.time_ns()}.bak"
    host.write(f"{repo}/{backup_name}", raw_bytes)

    # MESSAGE.md gets no .bak file (it would leave message content lying around
    # the repo); its previous bytes are held in memory for the rollback instead.
    try:
        old_message = host.read(message_file)
    except IOError:
        old_message = None

    try:
        host.write(message_file,
                   message.render(model["message"]["text"], model["message"]["image_paths"], variants))
        host.write(paths.config_path(platform, host.name), _dump(updated))
    except Exception:
        # Revert MESSAGE.md first — it is the write that already succeeded.
        # A failure in the revert or in restore() below is swallowed so the
        # original write error is always what surfaces, never a rollback error.
        try:
            if old_message is not None:
                host.write(message_file, old_message)
            else:
                # Nothing existed before this apply — don't leave the new
                # body on disk while the config rolls back around it.
                host.run(f"rm -f {_sq(message_file)}")
            restore(host, platform, backup_name)
        except Exception:
            pass
        raise

    _prune(host, platform)

    if not restart:
        return {"ok": True, "running": services.status(host, platform),
                "errors": [], "log_tail": "", "restarted": False}

    result = services.act(host, platform, "restart")

    return {
        "ok": result["ok"],
        "running": result["running"],
        "errors": [],
        "log_tail": "" if result["running"] else services.logs(host, platform, lines=50),
    }
