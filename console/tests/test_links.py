"""The group links list: what counts as a link and what counts as a way to join."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

LINKS_JS = Path(__file__).parent.parent / "static" / "links.js"


def group_links(msgs):
    node = shutil.which("node")
    if not node:
        pytest.skip("needs node")
    script = f"{LINKS_JS.read_text()}\nconsole.log(JSON.stringify(groupLinks({json.dumps(msgs)})));"
    return json.loads(subprocess.run([node, "-e", script], capture_output=True, text=True, check=True).stdout)


def only(text):
    return group_links([{"text": text, "dir": "in", "sender": "Aino", "ts": 1}])


def test_finds_links_in_text_and_trims_what_follows_them():
    assert [r["url"] for r in only("see https://example.com/a, (www.example.org/b). ok")] == [
        "https://example.com/a", "https://www.example.org/b"]
    assert [r["url"] for r in only("wiki https://example.com/a_(b) 👍")] == ["https://example.com/a_(b)"]
    assert [r["url"] for r in only("nice https://example.com/a👍")] == ["https://example.com/a"]
    assert only("no link in chat.me/foo or a.b or me@t.me/x") == []
    assert only("javascript:alert(1)") == []


def test_a_file_name_is_not_a_link():
    assert only("📎 www.example.com.pdf\nthe plan") == []
    assert [r["url"] for r in only("📎 Photo\nt.me/+abc")] == ["https://t.me/+abc"]


@pytest.mark.parametrize("text", [
    "https://signal.group/#CjQKIabc", "sgnl://signal.group/#CjQKIabc",
    "https://t.me/+abc", "t.me/joinchat/abc", "https://telegram.me/hikers", "https://t.me/addlist/abc",
    "tg://join?invite=abc",
])
def test_ways_to_join_a_group(text):
    assert only(text)[0]["join"] is True


@pytest.mark.parametrize("text", [
    "https://example.com/+abc", "https://t.me/hikers/123", "https://t.me/helper_bot", "https://t.me/share/url?url=x",
    "https://t.me/+", "https://t.me@evil.example/+abc", "https://t.me.evil.example/+abc", "https://signal.me/#p/abc",
])
def test_other_links_are_not_ways_to_join(text):
    assert only(text)[0]["join"] is False


@pytest.mark.parametrize("text,invite", [
    ("https://signal.group/#CjQKIabc", True), ("sgnl://signal.group/#CjQKIabc", True), ("signal.group/#CjQKIabc", True),
    ("https://signal.group/", False), ("http://signal.group/#abc", False),
    ("https://signal.group@evil.example/#abc", False), ("https://signal.group.evil.example/#abc", False),
    ("https://t.me/+abc", False),
])
def test_only_a_real_signal_invite_can_be_joined_from_the_console(text, invite):
    assert only(text)[0]["invite"] is invite


def test_a_link_shows_once_with_its_newest_sender_newest_first():
    rows = group_links([
        {"text": "https://example.com/a", "dir": "in", "sender": "Aino", "ts": 1},
        {"text": "https://example.com/b", "dir": "in", "sender": "Benny", "ts": 2},
        {"text": "again https://example.com/a", "dir": "out", "ts": 3},
    ])
    assert [(r["url"], r["sender"], r["ts"], r["count"]) for r in rows] == [
        ("https://example.com/a", None, 3, 2), ("https://example.com/b", "Benny", 2, 1)]


# ── Before joining: what a Telegram link leads to (console/linkinfo.py) ──

from console import linkinfo, runner  # noqa: E402


@pytest.mark.parametrize("url,target", [
    ("https://t.me/+AbC_d-1", ("invite", "AbC_d-1")), ("https://t.me/joinchat/AbC", ("invite", "AbC")),
    ("tg://join?invite=AbC", ("invite", "AbC")), ("https://telegram.me/hikers/", ("name", "hikers")),
    ("tg://resolve?domain=hikers", ("name", "hikers")),
    ("https://t.me/hikers/123", None), ("https://t.me/helper_bot", None), ("https://t.me/share", None),
    ("https://t.me/addlist/abc", None), ("https://t.me@evil.example/+abc", None),
    ("https://t.me.evil.example/+abc", None), ("https://t.me:8443/+abc", None), ("https://t.me/+a/../b", None),
    ("https://t.me/+", None), ("https://example.com/+abc", None), ("javascript:alert(1)", None),
])
def test_which_links_name_a_telegram_group(url, target):
    assert linkinfo.telegram_target(url) == target


class FakeHost:
    name = "local"

    def __init__(self, files=None):
        self.files = dict(files or {})

    def read(self, path):
        if path not in self.files:
            raise OSError(path)
        return self.files[path]

    def run(self, cmd):
        pass

    def write(self, path, data):
        self.files[path] = data


def _repo(platform):
    from console import paths
    return paths.repo_path(platform, "local")


def test_a_signal_invite_shows_the_group_only_if_you_are_in_it():
    import hashlib
    chats = {"chats": [{"id": "group.A", "name": "Quiz", "type": "group", "members": 996,
                        "invite": hashlib.sha256(b"CjQKIabc").hexdigest()}]}
    host = FakeHost({f"{_repo('signal')}/logs/chats.json": json.dumps(chats).encode()})
    got = linkinfo.preview(host, ["sgnl://signal.group/#CjQKIabc", "https://signal.group/#CjQKIother"], {})
    assert got == {
        "sgnl://signal.group/#CjQKIabc": {"app": "signal", "found": True, "name": "Quiz", "kind": "group",
                                          "members": 996, "member": True, "chat": "group.A"},
        "https://signal.group/#CjQKIother": {"app": "signal", "found": False, "reason": "signal"}}


def test_a_telegram_link_is_asked_of_the_automation_once_then_read_back(monkeypatch):
    import time
    monkeypatch.setattr(linkinfo, "_asked", {})
    host = FakeHost()
    features = {"telegram": ["control", "link_preview"]}
    url = "https://t.me/+AbC"
    assert linkinfo.preview(host, [url, "https://example.com/x"], features) == {
        url: {"app": "telegram", "pending": True}, "https://example.com/x": {"app": None, "found": False}}
    linkinfo.preview(host, [url], features)   # still waiting: not asked twice
    asked = [json.loads(v) for k, v in host.files.items() if "/control/preview-" in k]
    assert asked == [{"kind": "preview", "urls": [url]}]
    host.files[f"{_repo('telegram')}/logs/link_previews.json"] = json.dumps({
        "invite:AbC": {"found": True, "name": "Hikers", "kind": "group", "members": 12, "member": False,
                       "at": time.time()},
        "name:old": {"found": True, "name": "Gone", "at": time.time() - 90000}}).encode()
    assert linkinfo.preview(host, [url, "https://t.me/old_one"], features)[url] == {
        "app": "telegram", "found": True, "name": "Hikers", "kind": "group", "members": 12, "member": False}


def test_an_older_telegram_automation_is_never_asked(monkeypatch):
    monkeypatch.setattr(linkinfo, "_asked", {})
    host = FakeHost()
    got = linkinfo.preview(host, ["https://t.me/+AbC"], {"telegram": ["control"]})
    assert got == {"https://t.me/+AbC": {"app": "telegram", "found": False, "reason": "update"}}
    assert not host.files


def test_a_preview_request_carries_only_telegram_group_links():
    features = ["control", "link_preview"]
    runner.request(FakeHost(), "telegram", {"kind": "preview", "urls": ["https://t.me/+AbC", "tg://resolve?domain=hikers"]}, features)
    for platform, urls in [("telegram", ["https://example.com/+x"]), ("telegram", []), ("telegram", "https://t.me/+AbC"),
                           ("telegram", ["https://t.me/+a"] * 21), ("signal", ["https://t.me/+AbC"])]:
        with pytest.raises(ValueError):
            runner.request(FakeHost(), platform, {"kind": "preview", "urls": urls}, features)
    with pytest.raises(runner.NotSupported):
        runner.request(FakeHost(), "telegram", {"kind": "preview", "urls": ["https://t.me/+AbC"]}, ["control"])


def test_a_telegram_join_request_carries_only_a_telegram_group_link():
    class Host:
        name, files = "local", {}
        def run(self, cmd): pass
        def write(self, path, data): self.files[path] = data
    features = ["control", "conversations", "group_join"]
    runner.request(Host(), "telegram", {"kind": "join", "to": "-1001", "url": "https://t.me/+AbC"}, features)
    for url in ["https://signal.group/#CjQKIabc", "https://t.me/helper_bot", "https://t.me.evil.example/+abc"]:
        with pytest.raises(ValueError):
            runner.request(Host(), "telegram", {"kind": "join", "to": "-1001", "url": url}, features)


def test_someone_new_is_looked_up_by_the_automation_once_then_read_back(monkeypatch):
    import time
    monkeypatch.setattr(linkinfo, "_asked", {})
    host = FakeHost()
    features = ["control", "find_people"]
    assert linkinfo.find(host, "telegram", "aino_k", features) == {"pending": True}
    linkinfo.find(host, "telegram", "aino_k", features)   # still waiting: not asked twice
    asked = [json.loads(v) for k, v in host.files.items() if "/control/find-" in k]
    assert asked == [{"kind": "find", "query": "aino_k"}]
    host.files[f"{_repo('telegram')}/logs/lookups.json"] = json.dumps({
        "aino_k": {"found": True, "id": 4242, "name": "Aino K", "at": time.time()}}).encode()
    assert linkinfo.find(host, "telegram", "aino_k", features) == {"found": True, "id": 4242, "name": "Aino K"}


def test_a_find_request_carries_only_a_username_or_number_the_app_can_look_up():
    features = ["control", "find_people"]
    for platform, q in [("telegram", "aino_k"), ("telegram", "+358401234567"), ("signal", "aino.01")]:
        runner.request(FakeHost(), platform, {"kind": "find", "query": q}, features)
    for platform, q in [("telegram", "@aino_k"), ("telegram", "Aino_K"), ("telegram", "ab"), ("telegram", "+12"),
                        ("signal", "+358401234567"), ("signal", "aino"), ("signal", "aino.01; rm"), ("telegram", None)]:
        with pytest.raises(ValueError):
            runner.request(FakeHost(), platform, {"kind": "find", "query": q}, features)
    with pytest.raises(runner.NotSupported):
        runner.request(FakeHost(), "signal", {"kind": "find", "query": "aino.01"}, ["control"])


def test_a_captcha_request_carries_only_a_signal_captcha_link():
    features = ["control", "captcha"]
    good = "signalcaptcha://signal-hcaptcha.site.challenge.P1_abc-DEF_123"
    runner.request(FakeHost(), "signal", {"kind": "captcha", "to": "+15550001", "captcha": good}, features)
    for platform, req in [("telegram", {"to": "1", "captcha": good}), ("signal", {"to": "1", "captcha": "x y"}),
                          ("signal", {"to": "1", "captcha": "https://evil.example/" + "a" * 30}), ("signal", {"captcha": good})]:
        with pytest.raises(ValueError):
            runner.request(FakeHost(), platform, {"kind": "captcha", **req}, features)
    with pytest.raises(runner.NotSupported):
        runner.request(FakeHost(), "signal", {"kind": "captcha", "to": "1", "captcha": good}, ["control"])
