"""Secret-chat fixes: rekey turned off safely, and stale chat ids recovered.

No network: a fake Telethon client records the requests the manager sends.
"""

import asyncio
import logging
import sqlite3
import time

import pytest
from telethon_secret_chat import SecretChatManager
from telethon_secret_chat.secret_sechma.secretTL import (
    DecryptedMessageActionAbortKey,
    DecryptedMessageActionRequestKey,
    DecryptedMessageService,
)

import telegram_client
from telegram_client import SafeSecretChatManager, SecretChatNotReady, TelegramSender


class FakeClient:
    def __init__(self):
        self._log = {"secret_chat": logging.getLogger("fake.secret")}
        self.requests = []

    def add_event_handler(self, _handler):
        pass

    async def __call__(self, request):
        self.requests.append(request)

    async def get_entity(self, _uid):
        return object()


class FakePeer:
    id, access_hash, rekeying = 42, 7, [0]


def _manager(cls):
    m = cls(FakeClient())
    m.get_secret_chat = lambda peer: FakePeer()

    async def passthrough(_peer, message):
        return message  # skip real encryption; the request then carries the plain message

    m.encrypt_secret_message = passthrough
    return m


def test_the_library_rekey_crashes_as_seen_in_production():
    # Documents the upstream bug this module works around (telethon-secret-chat 0.2.4).
    m = _manager(SecretChatManager)

    async def dh():
        class C:
            g, p = 3, 2 ** 2048 - 1942289
        return C()

    m.get_dh_config = dh
    m.check_g_a = lambda *_: None
    with pytest.raises(AttributeError, match="_temp_rekeyed_secret_chats"):
        asyncio.run(m.rekey(FakePeer()))


def test_safe_manager_never_starts_a_rekey():
    m = _manager(SafeSecretChatManager)
    assert asyncio.run(m.rekey(FakePeer())) is None
    assert m.client.requests == []


def test_safe_manager_answers_a_peer_rekey_request_with_abort():
    m = _manager(SafeSecretChatManager)
    request = DecryptedMessageService(action=DecryptedMessageActionRequestKey(g_a=b"\x02" * 256, exchange_id=99))
    # Routed exactly the way the library dispatches incoming service messages.
    asyncio.run(m.handle_decrypted_message(request, FakePeer(), None))
    assert len(m.client.requests) == 1
    sent = m.client.requests[0].data
    assert isinstance(sent.action, DecryptedMessageActionAbortKey)
    assert sent.action.exchange_id == 99


def test_safe_manager_ignores_stray_accept_and_commit():
    m = _manager(SafeSecretChatManager)
    asyncio.run(m.commit_rekey(FakePeer(), object()))
    asyncio.run(m.complete_rekey(FakePeer(), object()))
    assert m.client.requests == []


# ── stale chat ids ──────────────────────────────────────────────────────────

class FakeSecretManager:
    def __init__(self, known):
        self.known, self.sent = known, []

    def get_secret_chat(self, chat_id):
        if chat_id not in self.known:
            raise ValueError("chat not found")

        class Chat:
            user_id = 555
        return Chat()

    async def send_secret_message(self, chat_id, message, ttl=0):
        self.sent.append(chat_id)


def _sender(known_ids, rows):
    s = TelegramSender(api_id=1, api_hash="x", session_path=":memory:", secret_db_path=":memory:")
    s.client = FakeClient()
    s.secret_manager = FakeSecretManager(known_ids)
    s._secret_conn = sqlite3.connect(":memory:")
    s._secret_conn.execute(f"CREATE TABLE {telegram_client.SECRET_TABLE} (id, user_id, created, temp)")
    s._secret_conn.executemany(f"INSERT INTO {telegram_client.SECRET_TABLE} VALUES (?, ?, ?, ?)", rows)
    return s


def test_stale_secret_id_falls_back_to_the_newest_established_chat_with_that_person():
    now = time.time()
    rows = [(11, 555, now - 300, 0), (22, 555, now - 100, 0), (33, 555, now - 10, 1), (44, 777, now, 0)]
    s = _sender({11, 22}, rows)
    asyncio.run(s.send({"type": "secret", "id": 999, "user_id": 555, "name": "P"}, "hi", None))
    assert s.secret_manager.sent == [22]  # newest *established* (temp=0) chat for user 555


def test_no_established_chat_still_reports_not_ready():
    s = _sender(set(), [(11, 555, time.time(), 1)])
    with pytest.raises(SecretChatNotReady):
        asyncio.run(s.send({"type": "secret", "id": 999, "user_id": 555, "name": "P"}, "hi", None))


def test_several_files_go_as_one_album_and_secret_chats_get_each_photo(tmp_path):
    from PIL import Image

    photo, other, clip = tmp_path / "a.png", tmp_path / "b.jpg", tmp_path / "c.mp4"
    Image.new("RGB", (8, 8)).save(photo)
    Image.new("RGB", (8, 8)).save(other)
    clip.write_bytes(b"not a photo")
    files = [str(photo), str(clip), str(other)]

    s = _sender({11}, [])
    albums = []

    async def send_file(entity, file, caption=None):
        albums.append((file, caption))
    s.client.send_file = send_file
    asyncio.run(s.send({"type": "group", "id": 1}, "hi", files))
    asyncio.run(s.send({"type": "dm", "id": 2}, "one", str(photo)))
    assert albums == [(files, "hi"), (str(photo), "one")]

    photos = []

    async def send_secret_photo(chat_id, path, *_, caption="", ttl=0):
        photos.append((chat_id, path, caption))
    s.secret_manager.send_secret_photo = send_secret_photo
    asyncio.run(s.send({"type": "secret", "id": 11, "name": "P"}, "hi", files))
    assert photos == [(11, str(photo), "hi"), (11, str(other), "")]   # the video is left out
    assert s.secret_manager.sent == []                                 # no extra text message

    with pytest.raises(FileNotFoundError):
        asyncio.run(s.send({"type": "group", "id": 1}, "hi", [str(photo), str(tmp_path / "gone.png")]))


def test_each_secret_message_gets_the_next_sequence_number_and_it_survives_a_restart():
    # Upstream re-read the chat from SQLite on every lookup and never saved the
    # counter, so every message went out as out_seq_no 0 and phones dropped them.
    import os
    from telethon_secret_chat.secret_methods import SecretChat

    class Client(FakeClient):
        async def _parse_message_text(self, message, _mode):
            return message, []

    conn = sqlite3.connect(":memory:")
    m = SafeSecretChatManager(Client(), session=conn)
    m.session.save_chat(SecretChat(5, 9, os.urandom(256), True, 77, None, layer=101, mtproto=2), False)
    seqs = []
    real = SecretChatManager.encrypt_secret_message

    async def spy(self, peer, message):
        seqs.append(self.generate_secret_out_seq_no(5))
        return await real(self, peer, message)

    SecretChatManager.encrypt_secret_message = spy
    try:
        asyncio.run(m.send_secret_message(5, "one"))
        asyncio.run(m.send_secret_message(5, "two"))
        again = SafeSecretChatManager(Client(), session=conn)   # a restart
        asyncio.run(again.send_secret_message(5, "three"))
    finally:
        SecretChatManager.encrypt_secret_message = real
    assert seqs == [1, 3, 5]   # out_seq_no * 2 + 1 for the side that created the chat
    row = conn.execute("SELECT out_seq_no, mtproto FROM plugin_secret_chats WHERE id = 5").fetchone()
    assert row == (3, 2)
    assert conn.execute("SELECT count(*) FROM plugin_secret_chats").fetchone() == (1,)
