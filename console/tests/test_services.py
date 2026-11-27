import pytest

from console import services


class FakeHost:
    def __init__(self, rc=0, out=""):
        self.name = "local"
        self.rc, self.out = rc, out
        self.commands = []

    def run(self, cmd):
        self.commands.append(cmd)
        return self.rc, self.out


def test_status_follows_the_exit_code():
    host = FakeHost(rc=0)
    assert services.status(host, "signal") is True
    assert host.commands[0] == "pm2 pid signal-automation | grep -q '[1-9]'"
    assert services.status(FakeHost(rc=1), "telegram") is False


def test_logs_substitutes_the_line_count():
    host = FakeHost(out="line one")
    assert services.logs(host, "telegram", lines=20) == "line one"
    assert "--lines 20" in host.commands[0]


def test_act_runs_the_verb_then_probes():
    host = FakeHost(rc=0)
    result = services.act(host, "telegram", "up")
    assert result == {"ok": True, "running": True, "error": None}
    assert host.commands[0].startswith("pm2 restart telegram-automation")


def test_failed_action_reports_the_error():
    result = services.act(FakeHost(rc=1, out="pm2: no such app"), "telegram", "down")
    assert result["ok"] is False
    assert "pm2" in result["error"]


def test_unknown_verb_raises():
    with pytest.raises(KeyError):
        services.act(FakeHost(), "telegram", "explode")
