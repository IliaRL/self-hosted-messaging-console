"""
telegram_client.py — Async wrapper around Telethon for sending scheduled
messages to groups, direct messages, and end-to-end-encrypted secret chats.

This is the Telegram analogue of signal-automation's ``signal_client.py``,
but where Signal used a stateless HTTP POST, Telegram requires a persistent
authenticated MTProto session, so this wrapper owns a long-lived
``TelegramClient`` and a ``SecretChatManager``.

Recipient dispatch
------------------
Every recipient in config.json carries a ``type``:

    - "group"  → client.send_message / send_file to a (usually negative) chat ID
    - "dm"     → client.send_message / send_file to a user ID or @username
    - "secret" → SecretChatManager.send_secret_message / send_secret_photo,
                 keyed by the secret-chat ID produced by setup_secret.py

Secret chats are end-to-end encrypted (the hard requirement for this project).
The crypto is handled by the maintained ``telethon-secret-chat`` extension —
we deliberately do NOT hand-roll AES-IGE / Diffie-Hellman.

Session safety
--------------
The ``.session`` file and the secret-chat SQLite DB are the keys to the
account and to every established secret chat. They must persist across
restarts (container restart / reboot) and must never be shared between two running
processes — Telethon session files are SQLite and concurrent writers corrupt
them. main.py therefore runs a SINGLE process for both scheduling and
listening.
"""

from __future__ import annotations

import asyncio
import io
import logging
import os
import sqlite3
from pathlib import Path
from typing import Optional

from telethon import TelegramClient
from telethon.tl.functions.messages import SendEncryptedServiceRequest
from telethon.tl.types import InputEncryptedChat, User
from telethon_secret_chat import SecretChatManager
from telethon_secret_chat.secret_sechma.secretTL import (
    DecryptedMessageActionAbortKey,
    DecryptedMessageService,
)
from telethon_secret_chat.storage.sqlite import TABLE_NAME as SECRET_TABLE

logger = logging.getLogger(__name__)


class TelegramSendError(Exception):
    """Raised when a send fails in a way the caller should log and skip."""


class SecretChatNotReady(TelegramSendError):
    """Raised when a secret-chat recipient has no established E2E session yet.

    This is expected until the peer taps "Accept" on the secret-chat invite
    created by setup_secret.py. The scheduler logs and skips, rather than
    crashing, so other recipients still get their messages.
    """


class DeletedTelegramAccount(TelegramSendError):
    """Raised when a recipient resolves to Telegram's deleted-account stub."""


class SafeSecretChatManager(SecretChatManager):
    """telethon-secret-chat 0.2.4 with key re-negotiation (rekey) turned off.

    The library's rekey cannot work with its own SQLite storage: every lookup
    builds a fresh SecretChat from the database and no rekey step saves, so the
    exchange state and the new key are lost between messages. ``updated`` is
    only written when a chat is created, so once a chat is 7 days old *every*
    send and receive starts a rekey — which then crashes on the dict the
    library never initialises (_temp_rekeyed_secret_chats), dropping incoming
    secret messages and failing outgoing ones.

    So: never start a rekey (the chat keeps its current end-to-end key), and
    answer a peer's rekey request with abortKey, which the protocol allows;
    both sides then keep the existing key and messages keep decrypting.
    """
    # ponytail: no periodic key rotation (forward secrecy) for secret chats;
    # upgrade path is a library whose rekey persists its state.

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._temp_rekeyed_secret_chats = {}  # upstream never creates it
        self._chats = {}  # chat id -> the one live SecretChat (see get_secret_chat)
        session = kwargs.get("session")
        self._secret_conn = session if isinstance(session, sqlite3.Connection) else None

    # Upstream builds a fresh SecretChat from SQLite on every lookup and never
    # saves the counters it bumps, so every message after the first went out
    # with the same out_seq_no and the phone dropped it as a duplicate; the
    # MTProto version and layer the phone negotiated were lost the same way.
    # One live object per chat, saved after every send and receive, fixes both.
    def get_secret_chat(self, chat_id):
        key = chat_id if isinstance(chat_id, int) else getattr(chat_id, "id", None)
        chat = self._chats.get(key)
        if chat is None:
            chat = super().get_secret_chat(chat_id)
            if chat is not None and key is not None:
                self._chats[key] = chat
        return chat

    def generate_secret_in_seq_no(self, chat_id):
        chat = self.get_secret_chat(chat_id)
        return chat.in_seq_no * 2 + chat.in_seq_no_x

    def generate_secret_out_seq_no(self, chat_id):
        chat = self.get_secret_chat(chat_id)
        return chat.out_seq_no * 2 + chat.out_seq_no_x

    def _persist(self, chat) -> None:
        # An UPDATE, not session.save_chat: the table has no key, so its
        # "insert or replace" adds a row and lookups keep reading the first.
        if chat is None or self._secret_conn is None:
            return
        self._secret_conn.execute(
            f"UPDATE {SECRET_TABLE} SET in_seq_no = ?, out_seq_no = ?, in_seq_no_x = ?, out_seq_no_x = ?,"
            " layer = ?, ttl = ?, ttr = ?, mtproto = ? WHERE id = ? AND temp = 0",
            (chat.in_seq_no, chat.out_seq_no, chat.in_seq_no_x, chat.out_seq_no_x,
             chat.layer, chat.ttl, chat.ttr, chat.mtproto, chat.id))
        self._secret_conn.commit()

    async def encrypt_secret_message(self, peer, message):
        chat = self.get_secret_chat(peer)
        data = await super().encrypt_secret_message(chat, message)
        self._persist(chat)
        return data

    async def handle_encrypted_update(self, event):
        try:
            return await super().handle_encrypted_update(event)
        finally:
            self._persist(self._chats.get(event.message.chat_id))

    async def close_secret_chat(self, peer):
        self._chats.pop(getattr(peer, "id", peer), None)
        return await super().close_secret_chat(peer)

    async def rekey(self, peer):
        return None

    async def accept_rekey(self, peer, action) -> None:
        peer = self.get_secret_chat(peer)
        logger.info("Declining a secret-chat key change; keeping the current key.")
        message = DecryptedMessageService(
            action=DecryptedMessageActionAbortKey(exchange_id=action.exchange_id)
        )
        message = await self.encrypt_secret_message(peer, message)
        await self.client(SendEncryptedServiceRequest(InputEncryptedChat(peer.id, peer.access_hash), message))

    async def commit_rekey(self, peer, action) -> None:
        return None  # only reachable if we had started a rekey, which we never do

    async def complete_rekey(self, peer, action) -> None:
        return None  # we always abort the peer's request, so there is nothing to complete


class TelegramSender:
    """Owns the Telethon client + secret-chat manager and performs sends."""

    def __init__(
        self,
        api_id: int,
        api_hash: str,
        session_path: str,
        secret_db_path: str,
        auto_accept_secret: bool = True,
        secret_ttl: int = 86400,
    ) -> None:
        self.api_id = api_id
        self.api_hash = api_hash
        self.session_path = session_path
        self.secret_db_path = secret_db_path
        self.auto_accept_secret = auto_accept_secret
        # Self-destruct timer (seconds) applied to every secret message sent.
        # The countdown starts when the recipient *reads* the message. Default
        # 86400 = 1 day, matching the project's "auto-delete after one day" goal.
        self.secret_ttl = int(secret_ttl)

        self.client: Optional[TelegramClient] = None
        self.secret_manager: Optional[SecretChatManager] = None
        self._secret_conn: Optional[sqlite3.Connection] = None

    # ──────────────────────────────────────────────────────────────────────────
    # Lifecycle
    # ──────────────────────────────────────────────────────────────────────────

    async def start(self, connect_poll_seconds: int = 10) -> None:
        """
        Connect to Telegram and attach the secret-chat manager.

        Retries the *connection* indefinitely (network may be down right after
        a reboot — the analogue of signal-automation's wait_for_api loop). Does
        NOT retry *authorization*: if the session is missing or revoked there
        is nothing a daemon can do without interactive input, so we raise a
        clear error telling the operator to run first_login.py.
        """
        self.client = TelegramClient(self.session_path, self.api_id, self.api_hash)

        attempt = 0
        while True:
            attempt += 1
            try:
                await self.client.connect()
                break
            except (OSError, ConnectionError) as exc:
                if attempt == 1:
                    logger.warning(
                        "Cannot reach Telegram (%s). Retrying every %ds until "
                        "the network is available — no restart needed.",
                        exc, connect_poll_seconds,
                    )
                elif attempt % 30 == 0:
                    logger.warning(
                        "Still waiting for Telegram connectivity (attempt %d).",
                        attempt,
                    )
                await asyncio.sleep(connect_poll_seconds)

        if not await self.client.is_user_authorized():
            raise TelegramSendError(
                "Telegram session is not authorized. Run `python first_login.py` "
                "once to log in (it will prompt for the login code and your 2FA "
                "password) and create the session file. Daemons cannot log in "
                "interactively."
            )

        # Secret-chat manager shares its own SQLite DB so established E2E chats
        # survive restarts. auto_accept lets incoming secret-chat invites
        # complete automatically (useful when the listener forwards incoming
        # secret messages to ntfy).
        self._secret_conn = sqlite3.connect(self.secret_db_path, check_same_thread=False)
        self.secret_manager = SafeSecretChatManager(
            self.client,
            session=self._secret_conn,
            auto_accept=self.auto_accept_secret,
        )

        me = await self.client.get_me()
        logger.info("Telegram connected and authorized.")

    async def stop(self) -> None:
        """Disconnect cleanly and close the secret-chat DB connection."""
        if self.client is not None:
            await self.client.disconnect()
        if self._secret_conn is not None:
            try:
                self._secret_conn.commit()
                self._secret_conn.close()
            except sqlite3.Error:
                pass

    # ──────────────────────────────────────────────────────────────────────────
    # Sending
    # ──────────────────────────────────────────────────────────────────────────

    async def send(self, recipient: dict, message: str, image_path: Optional[str | list[str]]) -> None:
        """
        Deliver *message* (+ optional photos/videos: one path or a list) to one
        recipient. Several go as one album with *message* as its caption.

        *recipient* is a config dict: {"type": "group"|"dm"|"secret",
        "id": <int|str>, "name": <str>, ...}.

        Raises
        ------
        TelegramSendError / SecretChatNotReady
            On a per-recipient failure the scheduler should log and skip.
        """
        if self.client is None:
            raise TelegramSendError("Client not started — call start() first.")

        rtype = (recipient.get("type") or "group").lower()
        rid = recipient.get("id")
        name = recipient.get("name") or str(rid)

        files = [image_path] if isinstance(image_path, str) else list(image_path or [])
        for f in files:
            self._verify_image(f)

        if rtype in ("group", "dm"):
            await self._send_plain(rid, message, files, name)
        elif rtype == "secret":
            await self._send_secret(rid, message, files, name, recipient.get("user_id"))
        else:
            raise TelegramSendError(
                f"Unknown recipient type '{rtype}' for '{name}'. "
                "Expected one of: group, dm, secret."
            )

    async def _send_plain(
        self, entity, message: str, files: list[str], name: str
    ) -> None:
        """Send to a group or DM via the regular (cloud) API."""
        assert self.client is not None
        try:
            resolved = await self.client.get_entity(entity)
            if isinstance(resolved, User) and getattr(resolved, "deleted", False):
                raise DeletedTelegramAccount(
                    f"Recipient '{name}' ({entity}) is a deleted Telegram account."
                )

            if files:
                # A list is an album; Telethon puts the caption on its first item.
                await self.client.send_file(resolved, files if len(files) > 1 else files[0], caption=message)
            else:
                await self.client.send_message(resolved, message)
            logger.debug("Plain send ok.")
        except DeletedTelegramAccount:
            raise
        except Exception as exc:  # noqa: BLE001
            raise TelegramSendError(f"Failed sending to '{name}' ({entity}): {exc}") from exc

    def secret_chat_count(self) -> int:
        """Established secret chats (for the console's health panel)."""
        if self._secret_conn is None:
            return 0
        try:
            return self._secret_conn.execute(f"SELECT count(*) FROM {SECRET_TABLE} WHERE temp = 0").fetchone()[0]
        except sqlite3.Error:
            return 0

    def _newest_chat_for_user(self, user_id) -> Optional[int]:
        """Newest established secret chat with *user_id*, or None."""
        if self._secret_conn is None or user_id is None:
            return None
        row = self._secret_conn.execute(
            f"SELECT id FROM {SECRET_TABLE} WHERE temp = 0 AND user_id = ? ORDER BY created DESC LIMIT 1",
            (user_id,),
        ).fetchone()
        return int(row[0]) if row else None

    async def _send_secret(
        self, chat_id, message: str, files: list[str], name: str, user_id=None
    ) -> None:
        """Send to an end-to-end-encrypted secret chat."""
        assert self.client is not None
        assert self.secret_manager is not None

        try:
            chat_id_int = int(chat_id)
        except (TypeError, ValueError) as exc:
            raise TelegramSendError(
                f"Secret recipient '{name}' has a non-integer id {chat_id!r}. "
                "Run setup_secret.py to create the chat and copy the printed id."
            ) from exc

        # get_secret_chat raises if the E2E session isn't established yet
        # (peer hasn't accepted, or this is a fresh session that never saw it).
        try:
            chat = self.secret_manager.get_secret_chat(chat_id_int)
        except Exception as exc:  # noqa: BLE001
            # Re-running setup_secret.py makes a new chat with a new id, leaving
            # the id in config.json pointing at nothing. Fall back to the newest
            # established chat with the same person.
            newest = self._newest_chat_for_user(user_id)
            if newest is None:
                raise SecretChatNotReady(
                    f"Secret chat for '{name}' (id={chat_id_int}) is not established. "
                    "Run setup_secret.py and have the recipient tap Accept, then retry."
                ) from exc
            logger.warning(
                "Secret chat id %s for '%s' no longer exists; using their newest chat %s. "
                "Update the id in config.json.", chat_id_int, name, newest,
            )
            chat_id_int = newest
            chat = self.secret_manager.get_secret_chat(chat_id_int)

        try:
            entity = await self.client.get_entity(chat.user_id)
            if isinstance(entity, User) and getattr(entity, "deleted", False):
                await self.secret_manager.close_secret_chat(chat)
                if self._secret_conn is not None:
                    self._secret_conn.commit()
                raise DeletedTelegramAccount(
                    f"Secret chat for '{name}' (id={chat_id_int}) belongs to a deleted Telegram account and was removed."
                )

            # ponytail: secret chats get photos only, one message each with the
            # caption on the first; a video needs duration/size we don't read.
            photos = [f for f in files if f.lower().endswith(SECRET_PHOTOS)]
            if len(photos) < len(files):
                logger.warning("Secret chats take photos only; %d other file(s) left out.", len(files) - len(photos))
            for i, photo in enumerate(photos):
                thumb, tw, th, w, h, size = _photo_attributes(photo)
                await self.secret_manager.send_secret_photo(
                    chat_id_int, photo, thumb, tw, th, w, h, size,
                    caption=message if i == 0 else "", ttl=self.secret_ttl,
                )
            if not photos:
                await self.secret_manager.send_secret_message(
                    chat_id_int, message, ttl=self.secret_ttl,
                )
            logger.debug("Secret send ok.")
        except DeletedTelegramAccount:
            raise
        except SecretChatNotReady:
            raise
        except Exception as exc:  # noqa: BLE001
            raise TelegramSendError(
                f"Failed sending secret message to '{name}' ({chat_id_int}): {exc}"
            ) from exc

    # ──────────────────────────────────────────────────────────────────────────
    # Helpers
    # ──────────────────────────────────────────────────────────────────────────

    @staticmethod
    def _verify_image(image_path: str) -> None:
        if not Path(image_path).is_file():
            raise FileNotFoundError(f"Image not found: {Path(image_path).resolve()}")


SECRET_PHOTOS = (".jpg", ".jpeg", ".png", ".gif", ".webp")


def _photo_attributes(image_path: str):
    """
    Return ``(thumb_bytes, thumb_w, thumb_h, w, h, size)`` for a secret-chat
    photo.

    send_secret_photo (unlike the cloud send_file) needs explicit dimensions
    and a JPEG thumbnail because the encrypted media descriptor carries them
    in plaintext metadata. We use Pillow to read the real dimensions and build
    a small thumbnail.
    """
    from PIL import Image  # local import so non-secret runs don't need Pillow

    size = os.path.getsize(image_path)
    with Image.open(image_path) as im:
        w, h = im.size
        thumb_im = im.convert("RGB")
        thumb_im.thumbnail((90, 90))
        tw, th = thumb_im.size
        buf = io.BytesIO()
        thumb_im.save(buf, format="JPEG", quality=70)
        thumb_bytes = buf.getvalue()

    return thumb_bytes, tw, th, w, h, size
