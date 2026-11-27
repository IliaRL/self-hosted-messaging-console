import pytest

from console.hosts import LocalHost, get_host


def test_local_write_is_atomic_and_readable(tmp_path):
    host = LocalHost()
    target = str(tmp_path / "f.json")
    host.write(target, b'{"a": 1}')
    assert host.read(target) == b'{"a": 1}'
    # no temp file left behind
    assert [p.name for p in tmp_path.iterdir()] == ["f.json"]


def test_local_write_cleans_up_tmp_file_on_failure(tmp_path):
    host = LocalHost()
    target = str(tmp_path / "f.json")
    # str is not bytes, so fh.write(data) raises TypeError before os.replace
    with pytest.raises(TypeError):
        host.write(target, "not bytes")
    assert list(tmp_path.iterdir()) == []


def test_local_exists_and_listdir(tmp_path):
    host = LocalHost()
    (tmp_path / "a.JPG").write_bytes(b"x")
    assert host.exists(str(tmp_path / "a.JPG"))
    assert not host.exists(str(tmp_path / "nope"))
    assert host.listdir(str(tmp_path)) == ["a.JPG"]
    assert host.listdir(str(tmp_path / "missing")) == []


def test_local_run_returns_rc_and_output():
    rc, out = LocalHost().run("echo hello")
    assert rc == 0
    assert "hello" in out


def test_get_host_knows_only_the_server():
    assert isinstance(get_host("local"), LocalHost)
    with pytest.raises(KeyError):
        get_host("cloud")
