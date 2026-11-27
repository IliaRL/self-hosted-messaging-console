"""Service status, control, and logs."""

from __future__ import annotations

from . import paths
from .hosts import _sq


def _cmd(host, platform: str, verb: str, lines: int = 50) -> str:
    template = paths.SERVICE_CMDS[(platform, host.name)][verb]
    return template.format(repo=_sq(paths.repo_path(platform, host.name)), n=int(lines))


def status(host, platform: str) -> bool:
    rc, _ = host.run(_cmd(host, platform, "status"))
    return rc == 0


def logs(host, platform: str, lines: int = 50) -> str:
    _, out = host.run(_cmd(host, platform, "logs", lines=lines))
    return out


def act(host, platform: str, verb: str) -> dict:
    if verb not in ("up", "down", "restart"):
        raise KeyError(verb)
    rc, out = host.run(_cmd(host, platform, verb))
    return {
        "ok": rc == 0,
        "running": status(host, platform),
        "error": None if rc == 0 else out,
    }
