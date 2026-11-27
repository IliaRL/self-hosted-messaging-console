"""Console-owned settings: saved recipient sets and the pause stash.

Lives beside the console (data/store.json), never in an automation repo — the
automations don't read it. Values are recipient ids, on/off flags and read
marks, plus "quick-replies": reply texts you saved yourself in Chats.
"""

from __future__ import annotations

import json
import os
import re
import threading

PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "store.json")
KEY_RE = re.compile(r"\A[a-z0-9:_-]{1,64}\Z")
_lock = threading.Lock()


def _read() -> dict:
    try:
        with open(PATH, encoding="utf-8") as fh:
            return json.load(fh)
    except (FileNotFoundError, ValueError):
        return {}


def get(key: str):
    if not KEY_RE.match(key):
        raise KeyError(key)
    return _read().get(key)


def put(key: str, value) -> None:
    if not KEY_RE.match(key):
        raise KeyError(key)
    with _lock:
        data = _read()
        if value is None:
            data.pop(key, None)
        else:
            data[key] = value
        os.makedirs(os.path.dirname(PATH), exist_ok=True)
        tmp = PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
        os.replace(tmp, PATH)
