"""policy.py is identical in both repos — this file is too."""
import json
import os
import random
from datetime import date

import pytest

import policy

TODAY = date(2026, 10, 14)
R = [
    {"id": "a", "name": "A", "enabled": True, "tags": ["core"]},
    {"id": "b", "name": "B", "enabled": True},
    {"id": "c", "name": "C", "enabled": False, "tags": ["core"]},
    {"id": 7, "name": "Seven", "enabled": True, "paused_until": "2026-10-14"},
]


@pytest.fixture(autouse=True)
def _in_tmp(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)


def test_no_targets_means_everyone_enabled():
    assert [r["id"] for r in policy.recipients_for({}, R)] == ["a", "b", 7]


def test_targets_by_tag_or_id_and_enabled_still_required():
    slot = {"targets": {"tags": ["core"], "ids": ["7"]}}
    assert [r["id"] for r in policy.recipients_for(slot, R)] == ["a", 7]


def test_one_off_dates_blackout_and_pause():
    assert policy.fires_today({"date": "2026-10-14"}, TODAY)
    assert not policy.fires_today({"date": "2026-10-15"}, TODAY)
    assert policy.fires_today({}, TODAY)
    assert policy.blackout({"blackout_dates": ["2026-10-14"]}, TODAY)
    assert not policy.blackout({}, TODAY)
    assert policy.paused(R[3], TODAY)                       # through that date
    assert not policy.paused(R[3], date(2026, 10, 15))
    assert not policy.paused(R[0], TODAY)


def test_pacing_bounds_and_bad_values():
    rng = random.Random(1)
    cfg = {"pacing": {"min_seconds": 5, "max_seconds": 9}}
    assert all(5 <= policy.pacing_delay(cfg, rng) <= 9 for _ in range(50))
    assert policy.pacing_delay({}) == 0
    assert policy.pacing_delay({"pacing": {"min_seconds": "x"}}) == 0
    assert policy.pacing_delay({"pacing": {"min_seconds": 4, "max_seconds": 1}}, rng) == 4


def test_history_lines_carry_no_message_and_trim():
    policy.record(0, R[0], "sent")
    policy.record("test", R[1], "failed:api")
    lines = [json.loads(l) for l in policy.HISTORY_FILE.read_text().splitlines()]
    assert [l["outcome"] for l in lines] == ["sent", "failed:api"]
    assert set(lines[0]) == {"at", "slot", "id", "name", "outcome"}
    with policy.HISTORY_FILE.open("a") as fh:   # a day-old line and a corrupt one
        fh.write(json.dumps({"at": "2000-01-01T00:00:00", "outcome": "sent"}) + "\nnot json\n")
    policy.trim_history()
    kept = [json.loads(l)["outcome"] for l in policy.HISTORY_FILE.read_text().splitlines()]
    assert kept == ["sent", "failed:api"]


def test_control_requests_are_consumed_once_and_malformed_dropped():
    policy.CONTROL_DIR.mkdir()
    (policy.CONTROL_DIR / "now-2.json").write_text(json.dumps({"kind": "now", "slot": 0}))
    (policy.CONTROL_DIR / "test-1.json").write_text(json.dumps({"kind": "test", "ids": ["b"]}))
    (policy.CONTROL_DIR / "now-3.json").write_text("{not json")
    (policy.CONTROL_DIR / "now-4.json.tmp").write_text(json.dumps({"kind": "now"}))
    got = policy.take_control_requests()
    assert [g["kind"] for g in got] == ["test", "now"]      # oldest first by time, malformed skipped
    assert sorted(os.listdir(policy.CONTROL_DIR)) == ["now-4.json.tmp"]  # in-flight write untouched
    assert policy.take_control_requests() == []


def test_two_takers_never_both_get_one_request(monkeypatch):
    # Replies have their own thread now: a second taker running while the first
    # is mid-read must not get the same request (it would send twice).
    from pathlib import Path
    policy.CONTROL_DIR.mkdir()
    (policy.CONTROL_DIR / "reply-1.json").write_text(json.dumps({"kind": "reply"}))
    orig, nested = Path.read_text, []

    def read(self, *a, **k):
        if not nested:
            nested.append(policy.take_control_requests())   # the other thread, right now
        return orig(self, *a, **k)

    monkeypatch.setattr(Path, "read_text", read)
    first = policy.take_control_requests()
    assert len(first) + len(nested[0]) == 1
    assert os.listdir(policy.CONTROL_DIR) == []


def test_request_recipients():
    slot = {"targets": {"tags": ["core"]}}
    # explicit ids win, even disabled or paused
    assert [r["id"] for r in policy.request_recipients({"kind": "test", "ids": ["c", 7]}, None, R, TODAY)] == ["c", 7]
    # a "now" without ids follows the slot audience minus paused
    assert [r["id"] for r in policy.request_recipients({"kind": "now"}, {}, R, TODAY)] == ["a", "b"]
    assert [r["id"] for r in policy.request_recipients({"kind": "now"}, slot, R, TODAY)] == ["a"]
    # a "test" without ids sends nowhere
    assert policy.request_recipients({"kind": "test"}, None, R, TODAY) == []


def test_runner_info_advertises_features():
    policy.write_runner_info("x")
    info = json.loads(policy.RUNNER_FILE.read_text())
    assert info["version"] == 2 and "targets" in info["features"]


def test_contact_name_is_always_text():
    from main import contact_name
    assert contact_name({"name": "Ann"}) == "Ann"
    assert contact_name({"name": "", "nickname": {"name": "", "given_name": "Bo", "family_name": "K"}}) == "Bo K"
    assert contact_name({"nickname": {"name": "Cy"}}) == "Cy"
    assert contact_name({"profile": {"given_name": "Di", "lastname": ""}}) == "Di"
    assert contact_name({"nickname": {"name": "", "given_name": "", "family_name": ""}}) == ""


def test_chat_file_only_resolves_console_uploads(tmp_path, monkeypatch):
    monkeypatch.setattr(policy, "FILES_DIR", tmp_path)
    token = "a" * 32
    (tmp_path / token).mkdir()
    (tmp_path / token / "photo.jpg").write_bytes(b"x")
    path = policy.chat_file(f"{token}/photo.jpg")
    assert path == tmp_path / token / "photo.jpg"
    for bad in (None, 5, "photo.jpg", f"{token}/../x", f"{token}/a/b", "../" + token + "/photo.jpg", f"{token}/missing.jpg"):
        assert policy.chat_file(bad) is None
    policy.drop_chat_file(path)
    assert not (tmp_path / token).exists()


def test_photos_without_a_caption_still_count():
    from receive_monitor import with_files
    assert with_files({"message": "hi"}) == "hi"
    assert with_files({"attachments": [{"contentType": "image/jpeg"}]}) == "📎 Photo"
    assert with_files({"message": "see", "attachments": [{"contentType": "application/pdf", "filename": "a.pdf"}]}) == "📎 a.pdf\nsee"
    assert with_files({}) == ""


def test_alerts_are_counted_per_day_and_old_days_dropped(tmp_path, monkeypatch):
    import json as _json
    from datetime import date, timedelta

    import policy as _policy

    monkeypatch.chdir(tmp_path)
    old = (date.today() - timedelta(days=3)).isoformat()
    _policy.set_health(alerts={old: 9}, secret_chats=2)
    _policy.count_alert()
    _policy.count_alert()
    data = _json.loads(_policy.HEALTH_FILE.read_text())
    assert data == {"alerts": {date.today().isoformat(): 2}, "secret_chats": 2}


def test_a_lookup_is_kept_a_day_and_names_a_first_message():
    import time
    policy.LOOKUPS_FILE.parent.mkdir(exist_ok=True)
    policy.save_lookup("aino_k", {"found": True, "id": 4242, "name": "Aino K"})
    policy.save_lookup("nobody", {"found": False, "reason": "none"})
    assert policy.found_name("4242") == "Aino K" and policy.found_name("1") == ""
    data = json.loads(policy.LOOKUPS_FILE.read_text())
    data["aino_k"]["at"] = time.time() - 90000
    policy.LOOKUPS_FILE.write_text(json.dumps(data))
    assert policy.found_name(4242) == ""
