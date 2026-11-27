"""Passkey lock.

Every /api/ route except /api/auth/* needs a session, and a session needs a
passkey enrolled here plus the phone's own unlock (Face ID) each time. Sessions
live in memory only, so a restart locks the console, and end after IDLE
seconds without a request.

Adding a passkey needs a one-time code made on the server itself:

    uv run python -m console.auth enroll

so holding the phone, or being on the tailnet, is not enough to add one.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import sys
import threading
import time
from datetime import datetime, timezone

import webauthn
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

DATA = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data")
KEYS = os.path.join(DATA, "passkeys.json")
ENROLL = os.path.join(DATA, "enroll.json")

RP_ID = os.getenv("CONSOLE_RP_ID", "").strip()          # the console's https host name
ORIGIN = os.getenv("CONSOLE_ORIGIN", "").strip() or f"https://{RP_ID}"
# Off only in demo mode (synthetic data), never against real accounts.
DISABLED = os.getenv("CONSOLE_AUTH", "") == "off" and bool(os.getenv("CONSOLE_FAKE_ROOT"))
IDLE = 10 * 60
CHALLENGE_TTL = 120
ENROLL_TTL = 10 * 60
ENROLL_TRIES = 5
COOKIE = "mc_session"

_sessions: dict[str, float] = {}     # token -> last request
_challenges: dict[bytes, float] = {}  # outstanding challenge -> expiry
_lock = threading.Lock()


class Denied(Exception):
    """Shown to the user as is, so it never says more than what to do next."""


# ── storage ───────────────────────────────────────────────────────────────

def _load(path: str, default):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (FileNotFoundError, ValueError):
        return default


def _save(path: str, data) -> None:
    os.makedirs(DATA, exist_ok=True)
    tmp = path + ".tmp"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
    os.replace(tmp, path)


def _keys() -> list[dict]:
    return _load(KEYS, [])


# ── sessions ──────────────────────────────────────────────────────────────

def _new_session() -> str:
    token = secrets.token_urlsafe(32)
    with _lock:
        _sessions[token] = time.monotonic()
    return token


def valid(token: str | None) -> bool:
    """True for a live session; each use pushes its idle deadline back."""
    if DISABLED:
        return True
    if not token or not RP_ID:
        return False
    now = time.monotonic()
    with _lock:
        for t, last in list(_sessions.items()):
            if now - last > IDLE:
                del _sessions[t]
        if token not in _sessions:
            return False
        _sessions[token] = now
        return True


def alive(token: str | None) -> bool:
    """Like valid(), but doesn't push the idle deadline back: a held-open
    stream (/api/events) must not keep a session unlocked on its own."""
    if DISABLED:
        return True
    with _lock:
        last = _sessions.get(token or "")
        return last is not None and time.monotonic() - last <= IDLE


def logout(token: str | None) -> None:
    with _lock:
        _sessions.pop(token or "", None)


def status(token: str | None) -> dict:
    return {"unlocked": valid(token), "enrolled": bool(_keys()), "ready": bool(RP_ID) or DISABLED}


# ── challenges ────────────────────────────────────────────────────────────

def _challenge() -> bytes:
    c = secrets.token_bytes(32)
    now = time.monotonic()
    with _lock:
        for k, exp in list(_challenges.items()):
            if exp < now:
                del _challenges[k]
        _challenges[c] = now + CHALLENGE_TTL
    return c


def _take_challenge(credential: dict) -> bytes:
    """The challenge this response signed, if we issued it and it's unused."""
    try:
        client = json.loads(base64url_to_bytes(credential["response"]["clientDataJSON"]))
        c = base64url_to_bytes(client["challenge"])
    except (KeyError, TypeError, ValueError):
        raise Denied("That didn't work. Try again.")
    with _lock:
        exp = _challenges.pop(c, 0)
    if exp < time.monotonic():
        raise Denied("That took too long. Try again.")
    return c


# ── enrolment ─────────────────────────────────────────────────────────────

def make_enroll_code() -> str:
    code = f"{secrets.randbelow(10**8):08d}"
    _save(ENROLL, {"hash": hashlib.sha256(code.encode()).hexdigest(),
                   "expires": time.time() + ENROLL_TTL, "tries": 0})
    return code


def _check_code(code: str, consume: bool) -> None:
    with _lock:
        e = _load(ENROLL, None)
        if not e or e["expires"] < time.time():
            raise Denied("No setup code is active. Make a new one on the server.")
        if not hmac.compare_digest(e["hash"], hashlib.sha256(str(code).strip().encode()).hexdigest()):
            e["tries"] += 1
            if e["tries"] >= ENROLL_TRIES:
                os.remove(ENROLL)
                raise Denied("Too many wrong codes. Make a new one on the server.")
            _save(ENROLL, e)
            raise Denied("Wrong setup code.")
        if consume:
            os.remove(ENROLL)


def _require_ready() -> None:
    if not RP_ID:
        raise Denied("The passkey lock isn't configured on the server.")


def register_options(code: str) -> str:
    _require_ready()
    _check_code(code, consume=False)
    return webauthn.options_to_json(webauthn.generate_registration_options(
        rp_id=RP_ID, rp_name="Messaging console", user_name="console",
        user_id=b"messaging-console", challenge=_challenge(),
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.REQUIRED,
            user_verification=UserVerificationRequirement.REQUIRED),
        exclude_credentials=[PublicKeyCredentialDescriptor(id=base64url_to_bytes(k["id"])) for k in _keys()],
    ))


def register(code: str, credential: dict) -> str:
    _require_ready()
    challenge = _take_challenge(credential)
    _check_code(code, consume=False)
    try:
        v = webauthn.verify_registration_response(
            credential=credential, expected_challenge=challenge, expected_rp_id=RP_ID,
            expected_origin=ORIGIN, require_user_verification=True)
    except Exception:  # noqa: BLE001 — any failed check is the same answer
        raise Denied("That passkey couldn't be verified.")
    _check_code(code, consume=True)
    with _lock:
        keys = _keys()
        keys.append({"id": bytes_to_base64url(v.credential_id),
                     "public_key": bytes_to_base64url(v.credential_public_key),
                     "sign_count": v.sign_count,
                     "added": datetime.now(timezone.utc).strftime("%Y-%m-%d")})
        _save(KEYS, keys)
    return _new_session()


# ── unlocking ─────────────────────────────────────────────────────────────

def login_options() -> str:
    _require_ready()
    return webauthn.options_to_json(webauthn.generate_authentication_options(
        rp_id=RP_ID, challenge=_challenge(),
        allow_credentials=[PublicKeyCredentialDescriptor(id=base64url_to_bytes(k["id"])) for k in _keys()],
        user_verification=UserVerificationRequirement.REQUIRED,
    ))


def login(credential: dict) -> str:
    _require_ready()
    challenge = _take_challenge(credential)
    key = next((k for k in _keys() if k["id"] == credential.get("id")), None)
    if not key:
        raise Denied("That passkey isn't enrolled here.")
    try:
        v = webauthn.verify_authentication_response(
            credential=credential, expected_challenge=challenge, expected_rp_id=RP_ID,
            expected_origin=ORIGIN, credential_public_key=base64url_to_bytes(key["public_key"]),
            credential_current_sign_count=key["sign_count"], require_user_verification=True)
    except Exception:  # noqa: BLE001
        raise Denied("That passkey couldn't be verified.")
    with _lock:
        keys = _keys()
        for k in keys:
            if k["id"] == key["id"]:
                k["sign_count"] = v.new_sign_count
        _save(KEYS, keys)
    return _new_session()


if __name__ == "__main__":
    if sys.argv[1:] == ["enroll"]:
        print(f"Setup code (one use, {ENROLL_TTL // 60} min, {ENROLL_TRIES} tries): {make_enroll_code()}")
    elif sys.argv[1:] == ["list"]:
        for k in _keys():
            print(k["added"], k["id"][:12] + "…")
    elif sys.argv[1:] == ["reset"]:
        _save(KEYS, [])
        print("All passkeys removed. Enroll a new one to get back in.")
    else:
        sys.exit("usage: python -m console.auth enroll | list | reset")
