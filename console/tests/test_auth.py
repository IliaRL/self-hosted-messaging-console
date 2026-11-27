"""The passkey lock, end to end, with a software authenticator standing in for
the phone (ES256, "none" attestation — what an iPhone passkey sends)."""

import base64
import hashlib
import json

import cbor2
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient

from console import app as app_mod, auth

RP = "console.example.ts.net"
b64u = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()  # noqa: E731


class Phone:
    def __init__(self, uv=True):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.cred_id = b"cred-" + bytes(11)
        self.uv = uv

    def _client(self, kind, options):
        return json.dumps({"type": kind, "challenge": options["challenge"],
                           "origin": f"https://{RP}"}).encode()

    def _flags(self, extra=0):
        return bytes([0x01 | (0x04 if self.uv else 0) | extra])

    def create(self, options):
        n = self.key.public_key().public_numbers()
        cose = cbor2.dumps({1: 2, 3: -7, -1: 1, -2: n.x.to_bytes(32, "big"), -3: n.y.to_bytes(32, "big")})
        auth_data = (hashlib.sha256(RP.encode()).digest() + self._flags(0x40) + bytes(4)
                     + bytes(16) + len(self.cred_id).to_bytes(2, "big") + self.cred_id + cose)
        return {"id": b64u(self.cred_id), "rawId": b64u(self.cred_id), "type": "public-key",
                "response": {"clientDataJSON": b64u(self._client("webauthn.create", options)),
                             "attestationObject": b64u(cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": auth_data}))},
                "clientExtensionResults": {}}

    def get(self, options):
        client = self._client("webauthn.get", options)
        auth_data = hashlib.sha256(RP.encode()).digest() + self._flags() + bytes(4)
        sig = self.key.sign(auth_data + hashlib.sha256(client).digest(), ec.ECDSA(hashes.SHA256()))
        return {"id": b64u(self.cred_id), "rawId": b64u(self.cred_id), "type": "public-key",
                "response": {"clientDataJSON": b64u(client), "authenticatorData": b64u(auth_data),
                             "signature": b64u(sig), "userHandle": None},
                "clientExtensionResults": {}}


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(auth, "DISABLED", False)
    monkeypatch.setattr(auth, "RP_ID", RP)
    monkeypatch.setattr(auth, "ORIGIN", f"https://{RP}")
    monkeypatch.setattr(auth, "DATA", str(tmp_path))
    monkeypatch.setattr(auth, "KEYS", str(tmp_path / "passkeys.json"))
    monkeypatch.setattr(auth, "ENROLL", str(tmp_path / "enroll.json"))
    monkeypatch.setattr(auth, "_sessions", {})
    return TestClient(app_mod.app, base_url=f"https://{RP}")


def enroll(client, phone):
    code = auth.make_enroll_code()
    opts = client.post("/api/auth/register/options", json={"code": code}).json()
    return client.post("/api/auth/register", json={"code": code, "credential": phone.create(opts)})


def unlock(client, phone):
    opts = client.post("/api/auth/login/options").json()
    return client.post("/api/auth/login", json={"credential": phone.get(opts)})


def test_api_is_locked_but_page_and_status_are_not(client):
    assert client.get("/api/chats?platform=signal&host=local").status_code == 401
    assert client.get("/").status_code == 200
    assert client.get("/api/auth/status").json() == {"unlocked": False, "enrolled": False, "ready": True}


def test_enroll_unlock_lock(client):
    phone = Phone()
    assert enroll(client, phone).status_code == 200
    assert client.get("/api/auth/status").json()["unlocked"]
    client.post("/api/auth/logout")
    client.cookies.clear()
    assert client.get("/api/auth/status").json() == {"unlocked": False, "enrolled": True, "ready": True}
    assert unlock(client, phone).status_code == 200
    assert client.get("/api/store/chat-seen").status_code == 200


def test_unlock_needs_face_id_and_the_enrolled_key(client):
    phone = Phone()
    enroll(client, phone)
    client.cookies.clear()
    phone.uv = False
    assert unlock(client, phone).status_code == 403             # right key, no Face ID
    other = Phone()
    other.key = ec.generate_private_key(ec.SECP256R1())         # same id, wrong key
    assert unlock(client, other).status_code == 403


def test_challenge_is_single_use(client):
    phone = Phone()
    enroll(client, phone)
    client.cookies.clear()
    opts = client.post("/api/auth/login/options").json()
    cred = phone.get(opts)
    assert client.post("/api/auth/login", json={"credential": cred}).status_code == 200
    client.cookies.clear()
    assert client.post("/api/auth/login", json={"credential": cred}).status_code == 403


def test_setup_code_is_one_use_and_limited(client):
    phone = Phone()
    code = auth.make_enroll_code()
    for _ in range(auth.ENROLL_TRIES - 1):
        assert client.post("/api/auth/register/options", json={"code": "00000000x"}).status_code == 403
    assert client.post("/api/auth/register/options", json={"code": code}).status_code == 200
    assert client.post("/api/auth/register/options", json={"code": "nope"}).status_code == 403   # 5th miss
    assert client.post("/api/auth/register/options", json={"code": code}).status_code == 403     # code gone
    assert enroll(client, phone).status_code == 200
    assert client.post("/api/auth/register/options", json={"code": code}).status_code == 403


def test_session_ends_after_idle(client, monkeypatch):
    enroll(client, Phone())
    token = client.cookies.get(auth.COOKIE)
    auth._sessions[token] -= auth.IDLE + 1
    assert client.get("/api/chats?platform=signal&host=local").status_code == 401


def test_unconfigured_server_stays_locked(client, monkeypatch):
    monkeypatch.setattr(auth, "RP_ID", "")
    assert client.get("/api/auth/status").json()["ready"] is False
    assert client.post("/api/auth/login/options").status_code == 403
    assert client.get("/api/overview").status_code == 401
