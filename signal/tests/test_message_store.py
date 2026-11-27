"""message_store.py is identical in both repos; the activity-purge test differs only in table names."""
import os
import sqlite3
import time

import pytest

import message_store


@pytest.fixture(autouse=True)
def _in_tmp(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)


def rows():
    with sqlite3.connect(message_store.DB_PATH) as c:
        return c.execute("SELECT chat, dir, text FROM messages ORDER BY ts").fetchall()


def test_add_and_dedupe_on_message_id():
    message_store.add(5, "dm", "Pat", "out", "hi", mid=11)
    message_store.add(5, "dm", "Pat", "out", "hi", mid=11)   # echo of the same send
    message_store.add(5, "dm", "Pat", "in", "yo")
    message_store.add(5, "dm", "Pat", "in", "yo")            # no mid: kept twice
    assert rows() == [("5", "out", "hi"), ("5", "in", "yo"), ("5", "in", "yo")]
    assert message_store.name_of(5) == "Pat"
    assert message_store.known(5) and not message_store.known(6)


def test_rows_older_than_a_day_are_deleted(monkeypatch):
    real = time.time
    monkeypatch.setattr(message_store.time, "time", lambda: real() - message_store.KEEP_SECONDS - 60)
    message_store.add(1, "dm", "", "out", "old")
    monkeypatch.setattr(message_store.time, "time", real)
    message_store.add(1, "dm", "", "out", "new")
    assert rows() == [("1", "out", "new")]

    monkeypatch.setattr(message_store.time, "time", lambda: real() + message_store.KEEP_SECONDS + 60)
    message_store.purge()
    assert rows() == []


def test_activity_purge_forgets_old_senders_and_counted_group_messages(monkeypatch, tmp_path):
    import group_activity as act

    monkeypatch.setattr(act, "DB_PATH", tmp_path / "group_activity.db")
    act.init_db()
    with act._connect() as c:
        c.execute("INSERT INTO dm_senders VALUES ('1', 'Old', datetime('now', '-2 days'))")
        c.execute("INSERT INTO dm_senders VALUES ('2', 'New', datetime('now'))")
        c.execute("INSERT INTO last_send VALUES ('group.OQ==', datetime('now', '-1 hour'))")
        c.execute("INSERT INTO group_messages (group_id, received_at) VALUES ('group.OQ==', datetime('now', '-2 hours'))")
        c.execute("INSERT INTO group_messages (group_id, received_at) VALUES ('group.OQ==', datetime('now'))")
        c.execute("INSERT INTO group_messages (group_id, received_at) VALUES ('group.OA==', datetime('now', '-9 days'))")
        c.execute("INSERT INTO group_messages (group_id, received_at) VALUES ('group.Nw==', datetime('now', '-3 days'))")
    act.purge()
    with act._connect() as c:
        assert c.execute("SELECT number FROM dm_senders").fetchall() == [("2",)]
        # 'group.OQ==': only the message after its last send; never sent to: 'group.Nw==' kept, 'group.OA==' past a week
        assert sorted(c.execute("SELECT group_id FROM group_messages").fetchall()) == [("group.Nw==",), ("group.OQ==",)]


def test_reactions_edits_quotes_and_deletes():
    message_store.add(5, "dm", "Pat", "in", "hi", mid=11)
    message_store.add(5, "dm", "Pat", "out", "hey", mid=12, quote=11)
    message_store.react(5, 11, "👍", mine=True)
    message_store.react(5, 12, "❤️", mine=False)
    message_store.edit(5, 12, "hey there")
    row = message_store.get(5, 12)
    assert (row["text"], row["edited"], row["quote"], row["react_them"]) == ("hey there", 1, "11", "❤️")
    assert message_store.get(5, 11)["react_me"] == "👍"
    message_store.react(5, 11, "", mine=True)
    assert message_store.get(5, 11)["react_me"] == ""
    message_store.remove(None, 12)       # Telegram: chat unknown
    message_store.remove(5, 11)
    # theirs stays as a placeholder (it alerted), with nothing of what it said
    row = message_store.get(5, 11)
    assert rows() == [("5", "in", message_store.DELETED)] and (row["react_me"], row["file"]) == (None, None)
    message_store.add(7, "group", "G", "in", "x", mid=13)
    message_store.remove(7, 13)          # a group's goes entirely
    assert message_store.get(7, 13) is None


def test_an_older_file_gets_the_new_columns():
    message_store.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(message_store.DB_PATH) as c:
        c.execute("CREATE TABLE messages (ts REAL NOT NULL, chat TEXT NOT NULL, type TEXT NOT NULL,"
                  " name TEXT NOT NULL DEFAULT '', dir TEXT NOT NULL, text TEXT NOT NULL, mid TEXT)")
        c.execute("INSERT INTO messages VALUES (?, '5', 'dm', '', 'in', 'old row', '9')", (time.time(),))
    message_store.react(5, 9, "😂", mine=False)
    assert message_store.get(5, 9)["react_them"] == "😂"


def test_files_kept_with_their_message_and_dropped_with_it(monkeypatch):
    ref = message_store.keep_file("../cat.jpg", b"jpeg")
    assert ref.endswith("/cat.jpg") and (message_store.MEDIA_DIR / ref).read_bytes() == b"jpeg"
    message_store.add(5, "dm", "", "in", "📎 cat.jpg", mid=1, file=ref)
    dup = message_store.keep_file("cat.jpg", b"jpeg")
    message_store.add(5, "dm", "", "in", "📎 cat.jpg", mid=1, file=dup)   # echo: second copy dropped
    assert not (message_store.MEDIA_DIR / dup).exists()
    assert message_store.get(5, 1)["file"] == ref
    message_store.remove(5, 1)
    assert not (message_store.MEDIA_DIR / ref).exists() and message_store.get(5, 1)["file"] is None

    old = message_store.keep_file("v.mp4", b"x")
    real = time.time
    monkeypatch.setattr(message_store.time, "time", lambda: real() + message_store.KEEP_SECONDS + 60)
    message_store.purge()
    assert not (message_store.MEDIA_DIR / old).exists()
    assert message_store.keep_file("big", b"x" * (message_store.MEDIA_MAX + 1)) is None


def _times(chat):
    with sqlite3.connect(message_store.DB_PATH) as c:
        return c.execute("SELECT mid, delivered_at, read_at FROM messages WHERE chat = ? ORDER BY ts", (str(chat),)).fetchall()


def test_signal_receipt_marks_only_that_persons_direct_messages_and_the_first_time_wins():
    message_store.add("+1", "dm", "", "out", "a", mid=10)
    message_store.add("+1", "dm", "", "in", "b", mid=11)
    message_store.add("+2", "dm", "", "out", "c", mid=10)
    message_store.add("group.x", "group", "", "out", "d", mid=12)
    message_store.receipt(("+1", "uuid", None), [10, 11, 12], 100.0, read=False)
    message_store.receipt(("+1", "uuid", None), [10], 200.0, read=True)
    message_store.receipt(("+1", "uuid", None), [10], 300.0, read=True)
    assert _times("+1") == [("10", 100.0, 200.0), ("11", None, None)]
    assert _times("+2") == [("10", None, None)]
    assert _times("group.x") == [("12", None, None)]
    message_store.receipt((None,), [10], 1.0, read=True)  # no sender: nothing to match, no error


def test_telegram_read_through_a_message_id_or_a_time():
    for mid in (9, 10, 100):  # compared as numbers: "100" must not sort before "9"
        message_store.add(5, "dm", "", "out", "x", mid=mid)
    message_store.read_through(5, 50.0, mid=10)
    message_store.read_through(5, 60.0, mid=10)
    assert _times(5) == [("9", None, 50.0), ("10", None, 50.0), ("100", None, None)]

    message_store.add(7, "secret", "", "out", "s")
    message_store.read_through(7, 70.0, ts=0)           # sent after that time: unread
    assert _times(7)[0][2] is None
    message_store.read_through(7, 70.0, ts=time.time() + 1)
    assert _times(7)[0][2] == 70.0


def test_keep_hours_comes_from_the_config_within_limits(monkeypatch):
    monkeypatch.setattr(message_store, "KEEP_SECONDS", message_store.KEEP_SECONDS)   # restored after
    for given, hours in [(48, 48), (0, 1), (10_000, message_store.KEEP_HOURS_MAX), (None, 24),
                         ("72", 24), (True, 24), (1.5, 1)]:
        message_store.set_keep_hours(given)
        assert message_store.KEEP_SECONDS == hours * 3600
    message_store.set_keep_hours(2)
    real = time.time
    monkeypatch.setattr(message_store.time, "time", lambda: real() - 3 * 3600)
    message_store.add(1, "dm", "", "out", "three hours ago")
    monkeypatch.setattr(message_store.time, "time", lambda: real() - 3600)
    message_store.add(1, "dm", "", "out", "an hour ago")
    monkeypatch.setattr(message_store.time, "time", real)
    message_store.purge()
    assert rows() == [("1", "out", "an hour ago")]


def test_unopened_direct_messages_outlive_the_day_until_seen(monkeypatch):
    now = time.time()
    day = message_store.KEEP_SECONDS
    message_store.add(1, "dm", "", "in", "unopened", mid=7, ts=now - day - 60,
                      file=message_store.keep_file("a.jpg", b"x"))
    message_store.add(1, "dm", "", "out", "my reply", mid=8, ts=now - day - 50)
    message_store.add(2, "secret", "", "in", "unopened secret", ts=now - day - 40)
    message_store.add(3, "group", "", "in", "group", ts=now - day - 30)
    message_store.add(1, "dm", "", "in", "a month old", ts=now - message_store.UNSEEN_KEEP_SECONDS - 60)
    old = now - day - 120
    for folder in message_store.MEDIA_DIR.iterdir():
        os.utime(folder, (old, old))
    message_store.purge()
    assert rows() == [("1", "in", "unopened"), ("2", "in", "unopened secret")]
    assert len(list(message_store.MEDIA_DIR.iterdir())) == 1   # its photo stays too

    assert message_store.seen_mid(1) == 0
    message_store.seen({"1": now - day - 60, "2": now})
    assert message_store.seen_mid(1) == 7
    message_store.seen({"1": now - day - 90})   # an older mark never lowers it
    assert message_store.seen_mid(1) == 7
    message_store.purge()
    assert rows() == [] and not list(message_store.MEDIA_DIR.iterdir())


def test_add_says_whether_it_kept_the_message():
    assert message_store.add(1, "dm", "", "in", "hi", mid=5)
    assert not message_store.add(1, "dm", "", "in", "hi", mid=5)


def test_ntfy_tries_again_when_ntfy_is_busy_but_not_on_a_bad_request(monkeypatch):
    import types

    import policy
    monkeypatch.setenv("NTFY_TOPIC", "t")
    monkeypatch.setattr(policy, "NTFY_RETRY_WAITS", (0, 0))
    monkeypatch.setattr(policy, "count_alert", lambda: None)
    answers = []

    def post(*a, **k):
        code = answers.pop(0)
        if code is None:
            raise OSError("down")
        return types.SimpleNamespace(ok=code == 200, status_code=code)

    monkeypatch.setattr(policy.requests, "post", post)
    answers[:] = [None, 503, 200]
    assert policy.ntfy("T", "b", "x") and not answers
    answers[:] = [429, 429, 429]
    assert not policy.ntfy("T", "b", "x") and not answers
    answers[:] = [400, 200]
    assert not policy.ntfy("T", "b", "x") and answers == [200]


def test_group_rows_keep_the_senders_id():
    message_store.add(-9, "group", "Club", "in", "hi", mid=1, sender="Ola", sender_id=42)
    message_store.add(-9, "group", "Club", "out", "yo", mid=2)
    with sqlite3.connect(message_store.DB_PATH) as c:
        assert c.execute("SELECT sender_id FROM messages ORDER BY mid").fetchall() == [("42",), (None,)]
    assert message_store.name_of(42) == "Ola"   # a first direct message to them is named
