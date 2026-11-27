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
    assert "'/srv/app/signal'/control/supervisor/state" in host.commands[0]
    assert services.status(FakeHost(rc=1), "telegram") is False


def test_logs_substitutes_the_line_count():
    host = FakeHost(out="line one")
    assert services.logs(host, "telegram", lines=20) == "line one"
    assert host.commands[0] == "tail -n 20 '/srv/app/telegram'/logs/telegram_automation.log"


def test_act_runs_the_verb_then_probes():
    host = FakeHost(rc=0)
    result = services.act(host, "telegram", "up")
    assert result == {"ok": True, "running": True, "error": None}
    assert "rm -f '/srv/app/telegram'/control/supervisor/paused" in host.commands[0]


def test_failed_action_reports_the_error():
    result = services.act(FakeHost(rc=1, out="container isn't answering"), "telegram", "down")
    assert result["ok"] is False
    assert "answering" in result["error"]


def test_unknown_verb_raises():
    with pytest.raises(KeyError):
        services.act(FakeHost(), "telegram", "explode")


def test_verbs_drive_the_real_supervisor(tmp_path, monkeypatch):
    """Start/Stop/Restart through docker/supervise.sh, no Docker needed."""
    import pathlib
    import subprocess

    from console import hosts, paths
    sup = pathlib.Path(__file__).resolve().parents[2] / "docker" / "supervise.sh"
    repo = tmp_path / "signal"
    repo.mkdir()
    monkeypatch.setattr(paths, "HOME", {"local": str(tmp_path)})
    proc = subprocess.Popen(["bash", str(sup), "sleep 600"], cwd=repo)
    try:
        host = hosts.LocalHost()
        assert services.act(host, "signal", "up")["running"] is True
        assert services.act(host, "signal", "restart") == {"ok": True, "running": True, "error": None}
        assert (repo / "control/supervisor/started").read_text().strip() == "2"
        assert services.act(host, "signal", "down") == {"ok": True, "running": False, "error": None}
        assert (repo / "control/supervisor/paused").exists()
    finally:
        proc.terminate()
        proc.wait(timeout=20)
