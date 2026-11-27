import json

import pytest
from fastapi.testclient import TestClient

from console import app as app_mod
from tests.test_apply import FakeHost


@pytest.fixture
def client(signal_config, telegram_config, monkeypatch):
    hosts = {
        "local": FakeHost("local", "/srv/app", running=True),
    }
    hosts["local"].files["/srv/app/signal/config.json"] = json.dumps(signal_config).encode()
    hosts["local"].files["/srv/app/signal/MESSAGE.md"] = b"## Message\nbody\n\n## Image\n\n"
    hosts["local"].files["/srv/app/signal/IMG's/a.JPG"] = b"x"

    monkeypatch.setattr(app_mod, "_host", lambda name: hosts[name])
    return TestClient(app_mod.app)


def test_state_returns_model_with_previews(client):
    body = client.get("/api/state?platform=signal&host=local").json()
    assert body["platform"] == "signal"
    assert body["threshold"] == 8
    assert body["message"]["text"] == "body"
    assert len(body["slots"]) == 2
    assert isinstance(body["slots"][0]["preview"], list)
    assert body["service"]["running"] is True


def test_state_rejects_an_unknown_platform(client):
    assert client.get("/api/state?platform=carrier-pigeon&host=local").status_code == 400


def test_state_rejects_an_unknown_host(client):
    assert client.get("/api/state?platform=signal&host=mars").status_code == 400


def test_apply_happy_path(client):
    model = client.get("/api/state?platform=signal&host=local").json()
    model["threshold"] = 11
    body = client.post("/api/apply", json={"platform": "signal", "host": "local", "model": model})
    assert body.status_code == 200
    assert body.json()["ok"] is True


def test_apply_returns_400_with_field_paths(client):
    model = client.get("/api/state?platform=signal&host=local").json()
    model["slots"][0]["time"] = "99:99"
    resp = client.post("/api/apply", json={"platform": "signal", "host": "local", "model": model})
    assert resp.status_code == 400
    assert resp.json()["detail"]["errors"] == ["slots[0].time"]


def test_images_lists_the_img_dir(client):
    assert client.get("/api/images?platform=signal&host=local").json() == ["a.JPG"]


def test_image_upload_is_stored_under_img_dir(client):
    resp = client.post(
        "/api/images",
        data={"platform": "signal", "host": "local"},
        files={"file": ("new.JPG", b"bytes", "image/jpeg")},
    )
    assert resp.status_code == 200
    assert resp.json()["image_path"] == "IMG's/new.JPG"


def test_image_upload_strips_path_components(client):
    resp = client.post(
        "/api/images",
        data={"platform": "signal", "host": "local"},
        files={"file": ("../../.env", b"bytes", "image/jpeg")},
    )
    assert resp.json()["image_path"] == "IMG's/.env"


def test_service_unknown_action_returns_400(client):
    resp = client.post("/api/service/frobnicate", json={"platform": "signal", "host": "local"})
    assert resp.status_code == 400


def test_image_upload_rejects_dotdot_filename(client):
    resp = client.post(
        "/api/images",
        data={"platform": "signal", "host": "local"},
        files={"file": ("..", b"bytes", "image/jpeg")},
    )
    assert resp.status_code == 400
    host = app_mod._host("local")
    assert not any(k.endswith("IMG's/..") for k in host.files)


def test_apply_write_failure_returns_500_without_internal_path(client):
    host = app_mod._host("local")
    host.fail_write_on = "config.json"
    model = client.get("/api/state?platform=signal&host=local").json()
    resp = client.post("/api/apply", json={"platform": "signal", "host": "local", "model": model})
    assert resp.status_code == 500
    assert "config.json" not in resp.text
    assert "/srv/app" not in resp.text


def test_logs_endpoint(client):
    assert client.get("/api/logs?platform=signal&host=local").json()["log"] == "log line"


def test_backups_and_restore(client):
    model = client.get("/api/state?platform=signal&host=local").json()
    model["threshold"] = 42
    client.post("/api/apply", json={"platform": "signal", "host": "local", "model": model})

    names = client.get("/api/backups?platform=signal&host=local").json()
    assert len(names) == 1

    resp = client.post("/api/restore", json={"platform": "signal", "host": "local", "name": names[0]})
    assert resp.status_code == 200
    assert client.get("/api/state?platform=signal&host=local").json()["threshold"] == 8


def test_restore_rejects_traversal(client):
    resp = client.post(
        "/api/restore", json={"platform": "signal", "host": "local", "name": "../../.env"}
    )
    assert resp.status_code == 400


# ── v2 routes ───────────────────────────────────────────────────────────────

def test_overview_lists_every_target_without_message_text(client):
    res = client.get("/api/overview")
    rows = {(r["platform"], r["host"]): r for r in res.json()}
    assert len(rows) == 2
    sig = rows[("signal", "local")]
    assert sig["running"] is True and sig["enabled"] == 1 and sig["total"] == 2
    assert all(set(e) == {"slot", "at"} for e in sig["upcoming"])
    assert rows[("telegram", "local")]["error"]  # no telegram config on the fake host
    assert "PLACEHOLDER" not in res.text and "body" not in res.text


def test_save_without_restart_skips_the_restart(client, signal_config):
    state = client.get("/api/state?platform=signal&host=local").json()
    res = client.post("/api/apply", json={"platform": "signal", "host": "local",
                                          "model": state, "restart": False})
    assert res.status_code == 200 and res.json()["restarted"] is False
    assert not any("supervisor/restart" in c for c in app_mod._host("local").commands)


def test_backup_diff_carries_no_message(client):
    state = client.get("/api/state?platform=signal&host=local").json()
    state["recipients"][1]["enabled"] = True
    client.post("/api/apply", json={"platform": "signal", "host": "local",
                                    "model": state, "restart": False})
    name = client.get("/api/backups?platform=signal&host=local").json()[0]
    res = client.get(f"/api/backups/diff?platform=signal&host=local&name={name}")
    body = res.json()
    assert body["backup"]["recipients"][1]["enabled"] is False
    assert body["current"]["recipients"][1]["enabled"] is True
    assert "PLACEHOLDER" not in res.text and "body" not in res.text
    assert client.get("/api/backups/diff?platform=signal&host=local&name=../x").status_code == 400


def test_store_round_trip_and_key_guard(client, tmp_path, monkeypatch):
    from console import store
    monkeypatch.setattr(store, "PATH", str(tmp_path / "store.json"))
    assert client.get("/api/store/sets:signal").json() == {"value": None}
    client.put("/api/store/sets:signal", json={"value": {"Core": ["group.AAAA"]}})
    assert client.get("/api/store/sets:signal").json() == {"value": {"Core": ["group.AAAA"]}}
    assert client.get("/api/store/..%2Fetc").status_code in (400, 404)
    assert client.put("/api/store/BAD KEY", json={"value": 1}).status_code == 400


def test_activity_counts_read_real_sqlite(tmp_path, monkeypatch):
    import sqlite3
    from console import activity, hosts, paths
    repo = tmp_path / "local" / "signal"
    (repo / "logs").mkdir(parents=True)
    (repo / "group_activity.py").write_text("def _normalize(g):\n    return g\n")
    (repo / "config.json").write_text(json.dumps({"groups": [
        {"id": "group.A"}, {"id": "group.B"}]}))
    conn = sqlite3.connect(repo / "logs" / "group_activity.db")
    conn.executescript("""
        CREATE TABLE group_messages (id INTEGER PRIMARY KEY, group_id TEXT, received_at TEXT);
        CREATE TABLE last_send (group_id TEXT PRIMARY KEY, sent_at TEXT);
        INSERT INTO last_send VALUES ('group.A', '2026-01-01 00:00:00');
        INSERT INTO group_messages (group_id, received_at) VALUES
          ('group.A', '2025-12-31 00:00:00'), ('group.A', '2026-01-02 00:00:00'),
          ('group.A', '2026-01-03 00:00:00');
    """)
    conn.commit(); conn.close()
    monkeypatch.setattr(paths, "HOME", {"local": str(tmp_path / "local")})
    got = activity.counts(hosts.LocalHost("local"), "signal")
    assert got == {"group.A": {"count": 2, "last_send": "2026-01-01 00:00:00"},
                   "group.B": {"count": None, "last_send": None}}


def test_library_photo_is_served_for_previews_and_nothing_else_is(client):
    ok = client.get("/api/image", params={"platform": "signal", "host": "local", "name": "a.JPG"})
    assert ok.status_code == 200 and ok.headers["content-type"] == "image/jpeg"
    for bad in ("../config.json", "x.html", ".env", ".."):
        assert client.get("/api/image", params={"platform": "signal", "host": "local", "name": bad}).status_code == 400
    assert client.get("/api/image", params={"platform": "signal", "host": "local", "name": "gone.png"}).status_code == 404


def test_image_upload_over_the_cap_is_refused(client, monkeypatch):
    monkeypatch.setattr(app_mod, "IMAGE_MAX", 4)
    resp = client.post("/api/images", data={"platform": "signal", "host": "local"},
                       files={"file": ("big.mp4", b"12345", "video/mp4")})
    assert resp.status_code == 413


def test_events_stream_tells_the_page_when_messages_db_changes(tmp_path, monkeypatch):
    import threading

    from console import hosts as hosts_mod, paths as p

    monkeypatch.setattr(p, "HOME", {"local": str(tmp_path)})
    monkeypatch.setattr(app_mod, "_host", lambda name: hosts_mod.LocalHost(name))
    monkeypatch.setattr(app_mod, "EVENTS_TICK", 0.05)
    calls = iter(range(40))   # the session "ends" after ~2 s, which ends the stream
    monkeypatch.setattr(app_mod.auth, "alive", lambda token: next(calls, None) is not None)
    db = tmp_path / "signal" / "logs" / "messages.db"
    db.parent.mkdir(parents=True)
    db.write_bytes(b"")
    def touch():
        with open(db, "ab") as fh:
            fh.write(b"x")
    threading.Timer(0.3, touch).start()
    with TestClient(app_mod.app).stream("GET", "/api/events?host=local") as resp:
        assert resp.headers["content-type"].startswith("text/event-stream")
        seen = "".join(resp.iter_text())
    assert "event: chats\ndata: signal\n\n" in seen


def test_events_need_a_known_local_host(client):
    assert client.get("/api/events?host=nowhere").status_code == 400


def test_alive_doesnt_extend_a_session(monkeypatch):
    from console import auth

    monkeypatch.setattr(auth, "DISABLED", False)
    monkeypatch.setitem(auth._sessions, "t", 100.0)
    monkeypatch.setattr(auth.time, "monotonic", lambda: 100.0 + auth.IDLE - 1)
    assert auth.alive("t") and auth._sessions["t"] == 100.0
    monkeypatch.setattr(auth.time, "monotonic", lambda: 100.0 + auth.IDLE + 1)
    assert not auth.alive("t") and not auth.alive(None)


def test_every_response_carries_the_security_headers(client):
    page = client.get("/")
    csp = page.headers["content-security-policy"]
    assert "script-src 'self'" in csp and "frame-ancestors 'none'" in csp and "unsafe-eval" not in csp
    assert "'unsafe-inline'" not in csp.split("script-src")[1].split(";")[0]
    for r in (page, client.get("/api/overview"), client.get("/sw.js")):
        assert r.headers["x-content-type-options"] == "nosniff"
        assert r.headers["x-frame-options"] == "DENY"
        assert r.headers["referrer-policy"] == "no-referrer"
    # the page runs no inline code, which the policy would block
    assert " onclick=" not in page.text and "<script>" not in page.text
