"""
signal_client.py — Thin, testable wrapper around the signal-cli REST API.

All HTTP calls are isolated here so main.py stays clean and this module
can be unit-tested with mocked responses.
"""

from __future__ import annotations

import base64
import json
import mimetypes
import os
import logging
import socket
from pathlib import Path
from typing import Optional

import requests
from requests.exceptions import ConnectionError, Timeout, RequestException


# A voice message from the console arrives as AAC in .m4a.
# ponytail: signal-cli-rest-api has no voice-note flag, so it goes as an audio attachment.
AUDIO_MIME = {".m4a": "audio/mp4", ".aac": "audio/aac", ".ogg": "audio/ogg"}

logger = logging.getLogger(__name__)


class SignalAPIError(Exception):
    """Raised when the Signal REST API returns a non-2xx status."""

    # Safe to log: the HTTP status and one known reason word, never the body
    # (which can echo numbers or text). "" when there was no HTTP answer.
    reason = ""
    status = 0
    # Signal's spam check: a 429 can carry challenge tokens, lifted by solving
    # a captcha and posting it to /v1/accounts/{number}/rate-limit-challenge.
    challenge_tokens: list = []


_REASONS = (  # substring in signal-cli's error → reason word
    ("rate limit", "rate-limited"), ("proof required", "rate-limited"), ("challenge", "rate-limited"),
    ("untrusted", "safety-number-changed"), ("unregistered", "not-on-signal"),
    ("not a member", "not-member"), ("timeout", "timeout"), ("timed out", "timeout"),
)


# The signal-cli daemon's own JSON-RPC port, for what the REST API can't do
# (joining from a link, username lookups). It listens on 127.0.0.1 inside the
# signal-cli container; this automation shares that container's network
# (docker-compose.yml), so it's reachable here without the Docker socket.
_host, _, _port = os.environ.get("SIGNAL_DAEMON", "127.0.0.1:6001").rpartition(":")
DAEMON = (_host, int(_port))


class SignalClient:
    """
    Thin wrapper around the signal-cli REST API.

    Parameters
    ----------
    base_url:
        URL where the container is reachable, e.g. ``http://127.0.0.1:8080``.
    phone_number:
        The registered sender number in E.164 format, e.g. ``+15550001234``.
    timeout:
        Per-request timeout in seconds (default 15).
    """

    def __init__(self, base_url: str, phone_number: str, timeout: int = 15) -> None:
        self.base_url = base_url.rstrip("/")
        self.phone_number = phone_number
        self.timeout = timeout
        self._session = requests.Session()
        self._session.headers.update({"Content-Type": "application/json"})

    # ──────────────────────────────────────────────────────────────────────────
    # Public helpers
    # ──────────────────────────────────────────────────────────────────────────

    def is_healthy(self) -> bool:
        """Return True if the Signal API server is reachable.

        Uses /v1/about as the probe endpoint — it is present on all versions
        of signal-cli-rest-api.  Any HTTP response (even a non-200) confirms
        the server is up; only a network-level error means it is truly down.
        """
        try:
            self._session.get(f"{self.base_url}/v1/about", timeout=self.timeout)
            return True
        except (ConnectionError, Timeout):
            return False

    def list_groups(self) -> list[dict]:
        """Groups this account is in (GET /v1/groups/{number}). Ids come back
        in the same ``group.…`` form config.json uses."""
        resp = self._session.get(
            f"{self.base_url}/v1/groups/{self.phone_number}", timeout=self.timeout
        )
        self._raise_for_status(resp)
        data = resp.json()
        return data if isinstance(data, list) else []

    def join_group(self, link: str) -> dict:
        """Join a group from an invite link. Returns signal-cli's answer, where
        onlyRequested means an admin still has to approve this account.

        ponytail: the REST API's /join takes a group id, so it can't use a link;
        this goes to the daemon inside the container. If the image ever adds an
        invite-link route, use that instead. The link travels on stdin, never argv.
        """
        answer = self._daemon("joinGroup", {"uri": link})
        if "error" in answer:
            raise SignalAPIError(f"joinGroup refused, code {answer['error'].get('code')}")
        return answer.get("result") or {}

    def find_username(self, username: str) -> dict | None:
        """{"id": their number, or their account id (ACI)} for a Signal
        username like "name.01", or None if nobody has it. The REST API has no
        username lookup, so this asks the daemon (getUserStatus, signal-cli
        0.13.4+), as join_group does."""
        answer = self._daemon("getUserStatus", {"username": [username]})
        found = (answer.get("result") or [None])[0] if "error" not in answer else None
        who = isinstance(found, dict) and found.get("isRegistered", True) and (found.get("number") or found.get("uuid"))
        return {"id": who} if who else None

    def submit_captcha(self, challenge_token: str, captcha: str) -> None:
        """Lift Signal's spam check (a 429 with challenge tokens) with a
        captcha solved at signalcaptchas.org/challenge/generate.html."""
        url = f"{self.base_url}/v1/accounts/{self.phone_number}/rate-limit-challenge"
        try:
            resp = self._session.post(url, json={"challenge_token": challenge_token, "captcha": captcha},
                                      timeout=self.timeout)
            self._raise_for_status(resp)
        except (ConnectionError, Timeout) as exc:
            raise SignalAPIError(f"Network error reaching Signal API at {self.base_url}: {exc}") from exc
        except RequestException as exc:
            raise SignalAPIError(f"Unexpected request error: {exc}") from exc

    def _daemon(self, method: str, params: dict) -> dict:
        """One JSON-RPC call to the signal-cli daemon; its answer ({"result"}
        or {"error"}). The link travels in the request body, never in argv."""
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method,
                           "params": {"account": self.phone_number, **params}})
        try:
            with socket.create_connection(DAEMON, timeout=45) as conn:
                conn.sendall(body.encode() + b"\n")
                # Other lines on this connection are incoming messages: only
                # the answer to this call (id 1) is read.
                for line in conn.makefile("rb"):
                    answer = json.loads(line)
                    if answer.get("id") == 1:
                        return answer
            raise ValueError("no answer")
        except (OSError, ValueError) as exc:
            raise SignalAPIError(f"Could not reach the signal-cli daemon: {type(exc).__name__}") from exc

    def send_message(
        self,
        group_id: str,
        message: str,
        image_path: Optional[str | list[str]] = None,
        quote: Optional[dict] = None,
        edit_timestamp: Optional[int] = None,
    ) -> dict:
        """
        Send a text message — optionally with attachments — to a Signal group.

        Parameters
        ----------
        group_id:
            The base64-encoded group identifier from Signal.
        message:
            Plain-text body of the message.
        image_path:
            Path to a file, or a list of them (photos and videos, sent as one
            message).  If *None* or empty, no attachment is sent.
        quote:
            {"timestamp", "author", "message"} of the message this replies to.
        edit_timestamp:
            Timestamp of your own earlier message to replace with *message*.

        Returns
        -------
        dict
            The parsed JSON response from the API.

        Raises
        ------
        SignalAPIError
            On any HTTP or network-level failure.
        """
        url = f"{self.base_url}/v2/send"
        payload: dict = {
            "message": message,
            "number": self.phone_number,
            "recipients": [group_id],
        }

        files = [image_path] if isinstance(image_path, str) else list(image_path or [])
        if files:
            payload["base64_attachments"] = [self._encode_image(f) for f in files]
        if quote:
            payload.update(quote_timestamp=int(quote["timestamp"]), quote_author=quote["author"],
                           quote_message=quote.get("message") or "")
        if edit_timestamp:
            payload["edit_timestamp"] = int(edit_timestamp)

        logger.debug("POST %s", url)

        try:
            resp = self._session.post(url, json=payload, timeout=self.timeout)
            self._raise_for_status(resp)
            return resp.json()
        except (ConnectionError, Timeout) as exc:
            raise SignalAPIError(
                f"Network error reaching Signal API at {self.base_url}: {exc}"
            ) from exc
        except RequestException as exc:
            raise SignalAPIError(f"Unexpected request error: {exc}") from exc

    def list_contacts(self, all_recipients: bool = False, timeout: int | None = None) -> list[dict]:
        """Contacts signal-cli knows (GET /v1/contacts/{number}); with
        *all_recipients*, everyone it has a profile for (slow: ~35 s for 11k)."""
        resp = self._session.get(
            f"{self.base_url}/v1/contacts/{self.phone_number}",
            params={"all_recipients": "true"} if all_recipients else None, timeout=timeout or self.timeout
        )
        self._raise_for_status(resp)
        data = resp.json()
        return data if isinstance(data, list) else []

    def set_expiration(self, number: str, name: str, seconds: int) -> None:
        """Set the disappearing-message timer for a direct chat (0 = off).

        The API takes it as a contact update, which also requires a name; pass
        the name you already know so the contact isn't renamed.
        """
        try:
            resp = self._session.put(
                f"{self.base_url}/v1/contacts/{self.phone_number}",
                json={"recipient": number, "name": name, "expiration_in_seconds": int(seconds)},
                timeout=self.timeout,
            )
            self._raise_for_status(resp)
        except (ConnectionError, Timeout) as exc:
            raise SignalAPIError(f"Network error reaching Signal API at {self.base_url}: {exc}") from exc
        except RequestException as exc:
            raise SignalAPIError(f"Unexpected request error: {exc}") from exc

    def react(self, recipient: str, author: str, timestamp: int, emoji: str, remove: bool = False) -> None:
        """React to one message in a direct chat, or take *emoji* back. *author*
        is whoever sent that message: them, or this number."""
        self._call("delete" if remove else "post", "/v1/reactions",
                   {"recipient": recipient, "reaction": emoji, "target_author": author, "timestamp": int(timestamp)})

    def remote_delete(self, recipient: str, timestamp: int) -> None:
        """Delete one of your own messages for everyone."""
        self._call("delete", "/v1/remote-delete", {"recipient": recipient, "timestamp": int(timestamp)})

    # ──────────────────────────────────────────────────────────────────────────
    # Private helpers
    # ──────────────────────────────────────────────────────────────────────────

    def _call(self, method: str, path: str, body: dict) -> None:
        try:
            resp = self._session.request(method, f"{self.base_url}{path}/{self.phone_number}",
                                         json=body, timeout=self.timeout)
            self._raise_for_status(resp)
        except (ConnectionError, Timeout) as exc:
            raise SignalAPIError(f"Network error reaching Signal API at {self.base_url}: {exc}") from exc
        except RequestException as exc:
            raise SignalAPIError(f"Unexpected request error: {exc}") from exc

    @staticmethod
    def _encode_image(image_path: str) -> str:
        """Return a data-URI string for any file at *image_path*, base64-encoded."""
        path = Path(image_path)
        if not path.is_file():
            raise FileNotFoundError(f"Image not found: {path.resolve()}")

        # mimetypes calls .m4a "audio/mp4a-latm" on some systems; Signal plays audio/mp4
        mime = AUDIO_MIME.get(path.suffix.lower()) or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        encoded = base64.b64encode(path.read_bytes()).decode("utf-8")
        # signal-cli-rest-api's data-URI form; the filename is what they see
        name = path.name.replace(";", "_").replace(",", "_")
        return f"data:{mime};filename={name};base64,{encoded}"

    @staticmethod
    def _raise_for_status(response: requests.Response) -> None:
        """Raise SignalAPIError with a human-readable message on non-2xx."""
        if not response.ok:
            try:
                detail = response.json()
            except ValueError:
                detail = response.text
            err = SignalAPIError(f"Signal API returned {response.status_code}: {detail}")
            low = str(detail).lower()
            word = next((w for k, w in _REASONS if k in low), "other")
            err.reason = f"{response.status_code} {word}"
            err.status = response.status_code
            if isinstance(detail, dict) and detail.get("challenge_tokens"):
                err.challenge_tokens = list(detail["challenge_tokens"])
                err.reason = f"{response.status_code} captcha-needed"
            raise err
