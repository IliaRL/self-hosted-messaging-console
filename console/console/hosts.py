"""Host abstraction — every filesystem and process touch goes through here.

LocalHost drives the server this console runs on. Tests swap in fakes.
"""

from __future__ import annotations

import os
import subprocess

from . import paths


def _sq(path: str) -> str:
    # ponytail: shlex.quote only quotes when it spots an "unsafe" char, so a
    # plain path comes back bare. We always want single quotes (and correct
    # apostrophe escaping for dirs like "IMG's"), so quote unconditionally.
    return "'" + path.replace("'", "'\\''") + "'"


class Host:
    name: str
    home: str

    def read(self, path: str) -> bytes:
        raise NotImplementedError

    def write(self, path: str, data: bytes) -> None:
        raise NotImplementedError

    def run(self, cmd: str, stdin: bytes | None = None) -> tuple[int, str]:
        raise NotImplementedError

    def listdir(self, path: str) -> list[str]:
        raise NotImplementedError

    def exists(self, path: str) -> bool:
        raise NotImplementedError


class LocalHost(Host):
    def __init__(self, name: str = "local") -> None:
        self.name = name
        self.home = paths.HOME[name]

    def read(self, path: str) -> bytes:
        with open(path, "rb") as fh:
            return fh.read()

    def write(self, path: str, data: bytes) -> None:
        tmp = f"{path}.tmp"
        try:
            with open(tmp, "wb") as fh:
                fh.write(data)
            os.replace(tmp, path)
        except Exception:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise

    def run(self, cmd: str, stdin: bytes | None = None) -> tuple[int, str]:
        proc = subprocess.run(cmd, shell=True, input=stdin, capture_output=True, timeout=120)
        return proc.returncode, (proc.stdout + proc.stderr).decode("utf-8", "replace").strip()

    def listdir(self, path: str) -> list[str]:
        try:
            return sorted(os.listdir(path))
        except FileNotFoundError:
            return []

    def exists(self, path: str) -> bool:
        return os.path.exists(path)


def get_host(name: str) -> Host:
    if name not in paths.HOSTS:
        raise KeyError(name)
    return LocalHost(name)
