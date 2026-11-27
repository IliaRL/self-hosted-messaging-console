"""Group activity — messages since the last send, per group, read-only.

Lets the UI say which groups the next scheduled send will skip under the
activity threshold. Counts and timestamps only: the activity databases hold
no message bodies, and this never opens them for writing.

The query runs as a fixed script in the automation's own folder, importing the repo's own key normaliser so the console and
the scheduler always agree on which row belongs to which group.
"""

from __future__ import annotations

import json

from . import paths
from .hosts import _sq

_SCRIPT = r"""
import json, sqlite3, sys
sys.path.insert(0, ".")
platform = sys.argv[1]
cfg = json.load(open("config.json", encoding="utf-8"))
if platform == "signal":
    from group_activity import _normalize as key
    ids, db, col = [g.get("id") for g in cfg.get("groups", [])], "logs/group_activity.db", "group_id"
else:
    from activity_tracker import _key as key
    ids = [r.get("id") for r in cfg.get("recipients", []) if r.get("type") == "group"]
    db, col = "logs/activity.db", "chat_id"
conn = sqlite3.connect("file:" + db + "?mode=ro", uri=True, timeout=5)
out = {}
for rid in ids:
    try:
        k = key(rid)
        row = conn.execute("SELECT sent_at FROM last_send WHERE " + col + " = ?", (k,)).fetchone()
        if row is None:
            out[str(rid)] = {"count": None, "last_send": None}
            continue
        n = conn.execute(
            "SELECT COUNT(*) FROM group_messages WHERE " + col + " = ? AND received_at > ?",
            (k, row[0]),
        ).fetchone()[0]
        out[str(rid)] = {"count": n, "last_send": row[0]}
    except Exception:
        continue
print(json.dumps(out))
"""


def counts(host, platform: str) -> dict[str, dict]:
    """{recipient id: {"count": int | None, "last_send": str | None}}.

    count None means no send history — the scheduler treats that as "always
    send". Any failure (no DB yet, host unreachable) returns {} so the UI simply
    shows no activity column rather than an error.
    """
    repo = paths.repo_path(platform, host.name)
    rc, out = host.run(f"cd {_sq(repo)} && python3 -c {_sq(_SCRIPT)} {platform}")
    if rc != 0:
        return {}
    try:
        data = json.loads(out.splitlines()[-1])
    except (ValueError, IndexError):
        return {}
    return data if isinstance(data, dict) else {}
