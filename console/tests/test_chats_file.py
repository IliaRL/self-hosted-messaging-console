import json

from console import runner


class FakeHost:
    name = "local"

    def __init__(self, data):
        self.data = data

    def read(self, path):
        return json.dumps(self.data).encode()


def test_contact_names_are_always_text():
    # signal-cli can return a nickname object where the picker expects text
    host = FakeHost({"chats": [{"id": "+10000000001", "type": "dm", "name": {"given_name": "A"}, "sub": None},
                               {"id": "+10000000002", "type": "dm", "name": "Bea", "sub": "+10000000002"}]})
    rows = runner.chats(host, "signal")["chats"]
    assert [(r["name"], r["sub"]) for r in rows] == [("", ""), ("Bea", "+10000000002")]


def test_chat_media_is_served_inline_only_for_photos_and_videos(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from console import app as app_mod, hosts, paths

    tok = "a" * 32
    media = tmp_path / "signal/logs/media" / tok
    media.mkdir(parents=True)
    (media / "cat.jpg").write_bytes(b"jpeg")
    (media / "x.svg").write_bytes(b"<svg onload=alert(1)>")
    monkeypatch.setitem(paths.HOME, "local", str(tmp_path))
    monkeypatch.setattr(app_mod, "_host", lambda name: hosts.LocalHost("local"))
    c = TestClient(app_mod.app)
    get = lambda f: c.get("/api/media", params={"platform": "signal", "host": "local", "file": f})  # noqa: E731

    r = get(f"{tok}/cat.jpg")
    assert r.status_code == 200 and r.content == b"jpeg" and r.headers["content-type"] == "image/jpeg"
    assert r.headers["content-disposition"].startswith("inline")
    (media / "voice.oga").write_bytes(b"ogg")
    r = get(f"{tok}/voice.oga")   # a voice note plays in the thread instead of downloading
    assert r.headers["content-type"] == "audio/ogg" and r.headers["content-disposition"].startswith("inline")
    r = get(f"{tok}/x.svg")
    assert r.headers["content-type"] == "application/octet-stream"
    assert r.headers["content-disposition"].startswith("attachment") and "sandbox" in r.headers["content-security-policy"]
    assert get(f"{tok}/../../config.json").status_code == 400
    assert get("../x/cat.jpg").status_code == 400
    assert get(f"{tok}/gone.jpg").status_code == 404


def test_member_counts_pass_through_only_when_they_are_numbers():
    host = FakeHost({"chats": [{"id": "a", "members": 12}, {"id": "b", "members": "12"}, {"id": "c"}, {"id": "d", "members": True}]})
    assert [r["members"] for r in runner.chats(host, "signal")["chats"]] == [12, None, None, None]



def test_thumbnails_shrink_photos_and_fall_back_to_the_original(tmp_path, monkeypatch):
    import io

    from fastapi.testclient import TestClient
    from PIL import Image

    from console import app as app_mod, hosts, paths

    tok = "b" * 32
    media = tmp_path / "signal/logs/media" / tok
    media.mkdir(parents=True)
    Image.new("RGB", (3000, 2000), "red").save(media / "big.jpg", "JPEG")
    (media / "broken.jpg").write_bytes(b"not a jpeg")
    (media / "clip.mp4").write_bytes(b"mp4")
    monkeypatch.setitem(paths.HOME, "local", str(tmp_path))
    monkeypatch.setattr(app_mod, "_host", lambda name: hosts.LocalHost("local"))
    c = TestClient(app_mod.app)
    get = lambda f, t=1: c.get("/api/media", params={"platform": "signal", "host": "local", "file": f, "thumb": t})  # noqa: E731

    r = get(f"{tok}/big.jpg")
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"
    assert max(Image.open(io.BytesIO(r.content)).size) == app_mod.THUMB_PX
    assert len(r.content) < (media / "big.jpg").stat().st_size
    assert get(f"{tok}/big.jpg", 0).content == (media / "big.jpg").read_bytes()   # the viewer gets the original
    assert get(f"{tok}/broken.jpg").content == b"not a jpeg"                       # unreadable: the original
    assert get(f"{tok}/clip.mp4").content == b"mp4"                                # not a photo: unchanged


def test_a_recording_is_converted_to_each_apps_voice_format():
    import io
    import shutil
    import wave

    import pytest
    if not shutil.which("ffmpeg"):
        pytest.skip("no ffmpeg here")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(8000); w.writeframes(b"\0\0" * 8000)
    name, data = runner.voice_note("telegram", "voice-1.webm", buf.getvalue())
    assert name == "voice-1.ogg" and data[:4] == b"OggS"
    name, data = runner.voice_note("signal", "voice-1.webm", buf.getvalue())
    assert name == "voice-1.m4a" and data[4:8] == b"ftyp"
    assert runner.voice_note("signal", "voice-2.m4a", b"x") == ("voice-2.m4a", b"x")   # an iPhone recording is already AAC
    assert runner.voice_note("telegram", "voice-3.webm", b"not audio") == ("voice-3.webm", b"not audio")   # ffmpeg fails: sent as is
