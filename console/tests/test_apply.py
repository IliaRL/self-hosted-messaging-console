import json

import pytest

from console import apply as apply_mod


class FakeHost:
    """In-memory host. Paths are dict keys; run() is scripted per command."""

    def __init__(self, name="local", home="/srv/app", running=True, reachable=True):
        self.name, self.home = name, home
        self.files: dict[str, bytes] = {}
        self.running = running
        self.commands: list[str] = []
        self.fail_write_on: str | None = None
        self.fail_write_count = 1  # how many matching writes still raise before succeeding
        self.write_log: list[str] = []  # paths of writes that actually landed, in order
        self._reachable = reachable

    def reachable(self):
        return self._reachable

    def read(self, path):
        if path not in self.files:
            raise IOError(path)
        return self.files[path]

    def write(self, path, data):
        # endswith, not `in` — otherwise this also trips on config.json.<ns>.bak
        if self.fail_write_on and path.endswith(self.fail_write_on) and self.fail_write_count > 0:
            self.fail_write_count -= 1
            raise IOError("disk on fire")
        self.write_log.append(path)
        self.files[path] = data

    def run(self, cmd):
        self.commands.append(cmd)
        if cmd.startswith("rm -f "):
            # apply.py quotes the path via hosts._sq; test paths never
            # contain a quote themselves, so a bare strip reverses it.
            self.files.pop(cmd[len("rm -f "):].strip("'"), None)
            return 0, ""
        if cmd.startswith('test "$(cat'):  # the status probe (paths._service)
            return (0 if self.running else 1), ""
        return 0, "log line"

    def listdir(self, path):
        prefix = path.rstrip("/") + "/"
        return sorted(
            k[len(prefix):] for k in self.files if k.startswith(prefix) and "/" not in k[len(prefix):]
        )

    def exists(self, path):
        return path in self.files


@pytest.fixture
def host(signal_config):
    h = FakeHost()
    h.files["/srv/app/signal/config.json"] = json.dumps(signal_config).encode()
    h.files["/srv/app/signal/MESSAGE.md"] = b"## Message\nold body\n\n## Image\n\n"
    return h


def good_model():
    return {
        "message": {"text": "new body", "image_paths": []},
        "slots": [
            {"time": "07:00", "mode": "weekly", "days": ["tuesday"], "interval_days": None, "enabled": True},
            {"time": "18:30", "mode": "weekly", "days": ["friday"], "interval_days": None, "enabled": False},
        ],
        "recipients": [
            {"type": "group", "id": "group.AAAA", "name": "Alpha", "enabled": True},
            {"type": "group", "id": "group.BBBB", "name": "Beta", "enabled": False},
        ],
        "threshold": 10,
    }


def test_read_state_returns_the_full_model(host):
    state = apply_mod.read_state(host, "signal")
    assert state["message"]["text"] == "old body"
    assert state["threshold"] == 8
    assert state["slots"][0]["time"] == "09:00"
    assert state["service"]["running"] is True


def test_apply_writes_config_and_message(host):
    result = apply_mod.apply(host, "signal", good_model())
    assert result["ok"] is True

    cfg = json.loads(host.files["/srv/app/signal/config.json"])
    assert cfg["min_messages_threshold"] == 10
    assert cfg["schedule"][0]["time"] == "07:00"
    assert cfg["schedule"][0]["message"] == "new body"
    assert cfg["schedule"][1]["message"] == "new body"
    assert cfg["account"]["phone_number"] == "${SIGNAL_PHONE_NUMBER}"

    md = host.files["/srv/app/signal/MESSAGE.md"].decode()
    assert "new body" in md


def test_apply_writes_json_in_update_message_format(host):
    apply_mod.apply(host, "signal", good_model())
    raw = host.files["/srv/app/signal/config.json"].decode()
    assert raw.startswith("{\n  ")
    assert raw.endswith("}\n")


def test_apply_takes_a_backup_first(host):
    before = host.files["/srv/app/signal/config.json"]
    apply_mod.apply(host, "signal", good_model())
    names = apply_mod.backups(host, "signal")
    assert len(names) == 1
    assert host.files[f"/srv/app/signal/{names[0]}"] == before


def test_apply_rejects_an_invalid_model_without_writing(host):
    before = dict(host.files)
    bad = good_model()
    bad["slots"][0]["time"] = "99:99"

    result = apply_mod.apply(host, "signal", bad)

    assert result["ok"] is False
    assert result["errors"] == ["slots[0].time"]
    assert host.files == before


def test_apply_restores_both_files_when_a_write_fails(host, monkeypatch):
    before_cfg = host.files["/srv/app/signal/config.json"]
    before_md = host.files["/srv/app/signal/MESSAGE.md"]
    host.fail_write_on = "config.json"   # MESSAGE.md is written first and succeeds
    host.fail_write_count = 1            # only the write inside the try block fails;
                                          # restore()'s own write must be allowed to run

    calls = []
    real_restore = apply_mod.restore

    def spy_restore(h, platform, name):
        calls.append(name)
        real_restore(h, platform, name)

    monkeypatch.setattr(apply_mod, "restore", spy_restore)

    with pytest.raises(IOError) as exc_info:
        apply_mod.apply(host, "signal", good_model())

    # The original write error surfaces, not a secondary rollback failure.
    assert str(exc_info.value) == "disk on fire"
    # restore() actually ran, against the backup this apply took.
    assert calls == apply_mod.backups(host, "signal")

    assert host.files["/srv/app/signal/config.json"] == before_cfg
    assert host.files["/srv/app/signal/MESSAGE.md"] == before_md


def test_apply_writes_message_before_config(host):
    apply_mod.apply(host, "signal", good_model())

    msg = "/srv/app/signal/MESSAGE.md"
    cfg = "/srv/app/signal/config.json"
    order = [p for p in host.write_log if p in (msg, cfg)]
    assert order == [msg, cfg]


def test_apply_removes_new_message_file_when_config_write_fails_and_none_existed_before(host):
    del host.files["/srv/app/signal/MESSAGE.md"]
    host.fail_write_on = "config.json"

    with pytest.raises(IOError):
        apply_mod.apply(host, "signal", good_model())

    assert "/srv/app/signal/MESSAGE.md" not in host.files


def test_apply_reports_a_failed_restart_without_rolling_back(host):
    host.running = False
    result = apply_mod.apply(host, "signal", good_model())
    assert result["running"] is False
    assert result["log_tail"] == "log line"
    cfg = json.loads(host.files["/srv/app/signal/config.json"])
    assert cfg["min_messages_threshold"] == 10


def test_backups_are_pruned_to_five(host):
    for i in range(7):
        model = good_model()
        model["threshold"] = i
        apply_mod.apply(host, "signal", model)
    assert len(apply_mod.backups(host, "signal")) == apply_mod.BACKUP_KEEP


def test_restore_puts_a_backup_back(host):
    apply_mod.apply(host, "signal", good_model())
    name = apply_mod.backups(host, "signal")[0]

    apply_mod.restore(host, "signal", name)

    cfg = json.loads(host.files["/srv/app/signal/config.json"])
    assert cfg["min_messages_threshold"] == 8


def test_restore_rejects_a_path_traversal_name(host):
    with pytest.raises(ValueError):
        apply_mod.restore(host, "signal", "../../.env")


def test_restore_rejects_a_name_with_a_trailing_newline(host):
    # `$` (unlike `\Z`) matches just before a trailing newline.
    with pytest.raises(ValueError):
        apply_mod.restore(host, "signal", "config.json.123.bak\n")


def test_restore_rejects_unicode_digits(host):
    # `\d` (unlike `[0-9]`) matches non-ASCII digits too.
    with pytest.raises(ValueError):
        apply_mod.restore(host, "signal", "config.json.٣٣.bak")


def test_prune_quotes_the_removal_path(host):
    for i in range(7):
        model = good_model()
        model["threshold"] = i
        apply_mod.apply(host, "signal", model)

    rm_cmds = [c for c in host.commands if c.startswith("rm -f ")]
    assert rm_cmds
    assert all(c.startswith("rm -f '") and c.endswith("'") for c in rm_cmds)


def test_a_group_the_automation_added_after_the_page_loaded_survives_a_save(signal_config):
    raw = json.loads(json.dumps(signal_config))
    model = apply_mod.adapters.normalize("signal", raw)
    first, second = model["recipients"][0]["id"], model["recipients"][1]["id"]
    model["seen_ids"] = [r["id"] for r in model["recipients"]]
    model["host"] = "local"
    model["recipients"] = [r for r in model["recipients"] if r["id"] != second]   # you remove one
    raw["groups"].append({"id": "group.joined", "name": "Joined", "enabled": True})  # it adds one

    host = type("H", (), {"name": "local"})()
    apply_mod._keep_added_since_load(host, "signal", model, raw)
    ids = [r["id"] for r in model["recipients"]]
    assert "group.joined" in ids and second not in ids and first in ids

    # Copying to the other machine replaces its list, as it always did.
    other = dict(model, recipients=[], host="cloud")
    apply_mod._keep_added_since_load(host, "signal", other, raw)
    assert other["recipients"] == []

