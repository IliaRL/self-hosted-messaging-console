"""Per-platform translation between each repo's native config.json and the one
common model the UI speaks.

Write-back is read-modify-write: denormalize() deep-copies the raw config and
replaces only the fields the UI owns. Everything else — ${ENV_VAR} tokens,
api.*, account.*, secret.*, logging.* — survives untouched. Never regenerate a
config from the model.

Slot message/image_path are deliberately NOT owned here; message.stamp() writes
them so MESSAGE.md stays the single source of truth.
"""

from __future__ import annotations

import copy

DEFAULT_THRESHOLD = 8
# How long the automation keeps Chats messages and their files (message_store,
# config.json "keep_hours"). Like pacing, written only when it isn't the default.
DEFAULT_KEEP_HOURS = 24
KEEP_HOURS_MAX = 7 * 24


def keep_hours(raw: dict) -> int:
    v = raw.get("keep_hours")
    return v if type(v) is int and 1 <= v <= KEEP_HOURS_MAX else DEFAULT_KEEP_HOURS

# Optional keys read by the automations' policy.py. Each is written only when
# set and removed when cleared, so a config that never used them round-trips
# byte-identical — same absence-preserving rule as days and the threshold.
SLOT_EXTRAS = ("targets", "variant", "start")  # start: an interval slot's first day
RECIPIENT_EXTRAS = ("tags", "paused_until", "bypass_threshold")


def _targets(value) -> dict | None:
    if not isinstance(value, dict):
        return None
    tags, ids = list(value.get("tags") or []), list(value.get("ids") or [])
    return {"tags": tags, "ids": ids} if tags or ids else None


def _slot_common(entry: dict, allow_interval: bool) -> dict:
    extras = {
        "targets": _targets(entry.get("targets")),
        "variant": entry.get("variant") or None,
        "start": (entry.get("start") or None) if allow_interval and entry.get("interval_days") else None,
        "date": None,
    }
    if entry.get("date"):
        return {
            "time": entry.get("time", ""),
            "mode": "once",
            "days": None,
            "interval_days": None,
            "enabled": entry.get("enabled", True),
            **extras,
            "date": entry["date"],
        }
    interval = entry.get("interval_days") if allow_interval else None
    if interval:
        return {
            "time": entry.get("time", ""),
            "mode": "interval",
            "days": None,
            "interval_days": interval,
            "enabled": entry.get("enabled", True),
            **extras,
        }
    return {
        "time": entry.get("time", ""),
        "mode": "weekly",
        "days": list(entry.get("days", [])),
        "interval_days": None,
        "enabled": entry.get("enabled", True),
        **extras,
    }


def _apply_slot(target: dict, slot: dict, allow_interval: bool) -> None:
    target["time"] = slot["time"]
    target["enabled"] = slot["enabled"]
    for key in SLOT_EXTRAS:
        value = _targets(slot.get(key)) if key == "targets" else slot.get(key)
        if value:
            target[key] = value
        else:
            target.pop(key, None)
    if slot.get("mode") == "once":
        target.pop("start", None)
        target["date"] = slot["date"]
        target.pop("days", None)
        target.pop("interval_days", None)
        return
    target.pop("date", None)
    if allow_interval and slot.get("mode") == "interval":
        target["interval_days"] = slot["interval_days"]
        target.pop("days", None)
    else:
        target.pop("start", None)
        days = list(slot.get("days") or [])
        # A slot with neither key present means "fires every day" to the
        # schedulers, distinct from an explicit days:[]. Only write the key
        # if it's non-empty or was already there — read-modify-write must
        # not manufacture a key the file never had.
        if days or "days" in target:
            target["days"] = days
        else:
            target.pop("days", None)
        target.pop("interval_days", None)


def _id_queue(originals: list[dict], key: str) -> dict[str, list[dict]]:
    queue: dict[str, list[dict]] = {}
    for old in originals:
        queue.setdefault(str(old.get(key)), []).append(old)
    return queue


def _drop_empty_tags(entry: dict) -> dict:
    # No tags / no pause / no override is written as no key, so a config that
    # never used them round-trips byte-identical.
    for key in RECIPIENT_EXTRAS:
        if not entry.get(key):
            entry.pop(key, None)
    return entry


def _recipient(r: dict, rtype: str) -> dict:
    return {
        "type": rtype,
        "id": r.get("id"),
        "name": r.get("name", ""),
        "enabled": r.get("enabled", True),
        "tags": list(r.get("tags") or []),
        "paused_until": r.get("paused_until") or None,
        "bypass_threshold": bool(r.get("bypass_threshold")),
    }


def _merge_extras(new: dict, queue: dict[str, list[dict]], key: str) -> dict:
    """Carry forward keys the UI does not own, pairing each new entry with the
    next not-yet-consumed original sharing its id — first-match-wins by id
    alone corrupts entries when two recipients share an id (or collide under
    str(), e.g. int 111 vs "111")."""
    bucket = queue.get(str(new[key]))
    if bucket:
        merged = dict(bucket.pop(0))
        merged.update(new)
        return merged
    return dict(new)


def normalize(platform: str, raw: dict) -> dict:
    if platform == "signal":
        recipients = [_recipient(g, "group") for g in raw.get("groups", [])]
        allow_interval = False
    else:
        recipients = [_recipient(r, r.get("type", "dm")) for r in raw.get("recipients", [])]
        allow_interval = True

    return {
        "slots": [_slot_common(e, allow_interval) for e in raw.get("schedule", [])],
        "recipients": recipients,
        "threshold": raw.get("min_messages_threshold", DEFAULT_THRESHOLD),
        "pacing": raw.get("pacing") or None,
        "blackout_dates": list(raw.get("blackout_dates") or []),
        "keep_hours": keep_hours(raw),
    }


def denormalize(platform: str, model: dict, raw: dict) -> dict:
    out = copy.deepcopy(raw)
    # Same absence-preserving rule as days: don't inject a threshold key a
    # config never had unless the model actually carries a non-default edit.
    if "min_messages_threshold" in out or model["threshold"] != DEFAULT_THRESHOLD:
        out["min_messages_threshold"] = model["threshold"]

    pacing = model.get("pacing")
    if pacing and (pacing.get("min_seconds") or pacing.get("max_seconds")):
        out["pacing"] = {"min_seconds": pacing.get("min_seconds", 0),
                         "max_seconds": pacing.get("max_seconds", pacing.get("min_seconds", 0))}
    else:
        out.pop("pacing", None)
    if model.get("blackout_dates"):
        out["blackout_dates"] = sorted(set(model["blackout_dates"]))
    else:
        out.pop("blackout_dates", None)

    keep = model.get("keep_hours", DEFAULT_KEEP_HOURS)
    if keep != DEFAULT_KEEP_HOURS:
        out["keep_hours"] = keep
    else:
        out.pop("keep_hours", None)

    allow_interval = platform == "telegram"
    old_slots = raw.get("schedule", [])
    slots: list[dict] = []
    for i, slot in enumerate(model["slots"]):
        base = copy.deepcopy(old_slots[i]) if i < len(old_slots) else {
            "message": "",
            "image_path": None,
        }
        _apply_slot(base, slot, allow_interval)
        slots.append(base)
    out["schedule"] = slots

    if platform == "signal":
        queue = _id_queue(raw.get("groups", []), "id")
        out["groups"] = [
            _drop_empty_tags({k: v for k, v in _merge_extras(r, queue, "id").items() if k != "type"})
            for r in model["recipients"]
        ]
    else:
        queue = _id_queue(raw.get("recipients", []), "id")
        out["recipients"] = [_drop_empty_tags(_merge_extras(r, queue, "id")) for r in model["recipients"]]

    return out
