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


def test_media_text_labels_files():
    from types import SimpleNamespace as NS
    from main import media_text
    assert media_text(NS(file=None, raw_text="hi")) == "hi"
    assert media_text(NS(file=NS(name=None), photo=object(), raw_text="")) == "📎 Photo"
    assert media_text(NS(file=NS(name="a.pdf"), photo=None, raw_text="see")) == "📎 a.pdf\nsee"
    assert media_text(NS(file=None, raw_text="")) == "(no text)"


def test_media_text_shows_links_hidden_behind_text_or_on_buttons():
    from types import SimpleNamespace as NS
    from main import media_text
    msg = NS(file=None, raw_text="Join here, or see https://example.com/a",
             entities=[NS(url="https://t.me/+abc"), NS(url="https://example.com/a"), NS()],  # a bold word has no url
             reply_markup=NS(rows=[NS(buttons=[NS(url="https://t.me/+abc"), NS(url="https://t.me/+def"), NS(text="Vote")])]))
    assert media_text(msg) == ("Join here, or see https://example.com/a\n"
                               "🔗 https://t.me/+abc\n🔗 https://t.me/+def")


@pytest.mark.parametrize("url,target", [
    ("https://t.me/+AbC_d-1", ("invite", "AbC_d-1")), ("t.me/joinchat/AbC", None),  # no scheme: the console adds it
    ("https://t.me/joinchat/AbC", ("invite", "AbC")), ("tg://join?invite=AbC", ("invite", "AbC")),
    ("https://telegram.me/hikers/", ("name", "hikers")), ("tg://resolve?domain=hikers", ("name", "hikers")),
    ("https://t.me/hikers/123", None), ("https://t.me/helper_bot", None), ("https://t.me@evil.example/+abc", None),
    ("https://t.me.evil.example/+abc", None), ("https://t.me:8443/+abc", None), ("https://signal.group/#abc", None),
    (None, None),
])
def test_which_links_a_join_request_may_carry(url, target):
    from main import join_target
    assert join_target(url) == target


def test_only_the_asked_for_kinds_are_taken(tmp_path):
    policy.CONTROL_DIR.mkdir()
    for name in ("preview-2.json", "reply-1.json", "preview-3.json"):
        (policy.CONTROL_DIR / name).write_text(json.dumps({"kind": name.split("-")[0], "n": name}))
    assert [r["n"] for r in policy.take_control_requests(("preview",))] == ["preview-2.json", "preview-3.json"]
    assert [r["n"] for r in policy.take_control_requests()] == ["reply-1.json"]


def test_link_previews_are_kept_a_day_at_most(tmp_path):
    import time
    import main
    (tmp_path / "logs").mkdir()
    main.save_previews({"invite:a": {"found": True, "at": time.time()}, "name:b": {"found": True, "at": time.time() - 90000}})
    assert list(main.load_previews()) == ["invite:a"]


def test_a_preview_request_writes_what_each_link_leads_to(tmp_path):
    import asyncio
    import time
    from types import SimpleNamespace
    import main
    from telethon import errors
    from telethon.tl.types import ChatInvite, User

    class Client:
        async def __call__(self, req):
            if getattr(req, "hash", None) == "Gone":
                raise errors.InviteHashExpiredError(request=req)
            if hasattr(req, "hash"):
                return ChatInvite(title="Hikers", photo=None, participants_count=110, color=0, broadcast=True,
                                  channel=True, request_needed=False)
            return SimpleNamespace(chats=[], users=[User(id=5, first_name="Aino")])

    (tmp_path / "logs").mkdir()
    me = SimpleNamespace(sender=SimpleNamespace(client=Client()))
    for name in ("_invite_info", "_name_info", "_entity_info"):
        setattr(me, name, getattr(main.Automation, name).__get__(me))
    urls = ["https://t.me/+Hike", "https://t.me/+Gone", "https://t.me/ainoaino", "https://example.com/+x"]
    asyncio.run(main.Automation._preview(me, {"urls": urls}))
    got = {k: {f: v[f] for f in v if f != "at"} for k, v in main.load_previews().items()}
    assert got == {"invite:Hike": {"found": True, "name": "Hikers", "kind": "channel", "members": 110,
                                   "member": False, "approval": False},
                   "invite:Gone": {"found": False},
                   "name:ainoaino": {"found": True, "name": "Aino", "kind": "person"}}
    assert all(v["at"] <= time.time() for v in main.load_previews().values())


def test_media_reads_several_files_or_the_one_older_configs_have():
    import policy
    assert policy.media({"image_path": "a.jpg"}) == ["a.jpg"]
    assert policy.media({"image_path": "a.jpg", "image_paths": ["a.jpg", "b.mp4"]}) == ["a.jpg", "b.mp4"]
    assert policy.media({"image_path": None}) == [] and policy.media(None) == []
    assert "multi_media" in policy.FEATURES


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
