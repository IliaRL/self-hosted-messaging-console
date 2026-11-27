"""All-or-nothing validation of an incoming model.

Returns FIELD PATHS only. An error string must never contain a field's value —
values here are message bodies and real recipient IDs.

Disabling every slot or every recipient is deliberately legal: that is how an
automation gets paused. The UI warns; the server applies.
"""

from __future__ import annotations

import re
from datetime import date
from typing import Callable

from .message import MAX_MEDIA

_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")

DAYS = {"monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"}
TYPES = {"group", "dm", "secret"}
_VARIANT_NAME_RE = re.compile(r"\A[\w][\w '-]{0,39}\Z")


def _iso_date(value) -> bool:
    try:
        date.fromisoformat(str(value))
        return len(str(value)) == 10
    except ValueError:
        return False


def _has_heading_line(text: str) -> bool:
    return any(line.lstrip().startswith("##") for line in text.splitlines())


def features_used(model: dict) -> set[str]:
    """Runner features (policy.FEATURES) this model relies on."""
    used = set()
    for slot in model.get("slots", []):
        if slot.get("targets") and (slot["targets"].get("tags") or slot["targets"].get("ids")):
            used.add("targets")
        if slot.get("variant"):
            used.add("variants")
        if slot.get("mode") == "once":
            used.add("one_off")
        if slot.get("mode") == "interval" and slot.get("start"):
            used.add("interval_start")
    for r in model.get("recipients", []):
        if r.get("paused_until"):
            used.add("paused_until")
        if r.get("bypass_threshold"):
            used.add("bypass_threshold")
    pacing = model.get("pacing") or {}
    if pacing.get("min_seconds") or pacing.get("max_seconds"):
        used.add("pacing")
    if model.get("blackout_dates"):
        used.add("blackout_dates")
    if model.get("keep_hours", 24) != 24:
        used.add("keep_hours")
    if (model.get("message") or {}).get("variants"):
        used.add("variants")
    msg = model.get("message") or {}
    if any(len(m.get("image_paths") or []) > 1 for m in [msg, *(msg.get("variants") or [])]):
        used.add("multi_media")
    return used


def _bad_media(paths, image_exists) -> bool:
    return (not isinstance(paths, list) or len(paths) > MAX_MEDIA or len(set(paths)) != len(paths)
            or not all(isinstance(p, str) and p.strip() and "\n" not in p and image_exists(p) for p in paths))


def validate(
    platform: str,
    model: dict,
    image_exists: Callable[[str], bool],
    features: set[str] | frozenset[str] = frozenset(),
) -> list[str]:
    """*features* is what the automation on the target host says it supports
    (logs/runner.json). A model using anything else is refused: an older
    automation would silently ignore a targeted slot and send it to everyone."""
    errors: list[str] = []

    if features_used(model) - set(features):
        errors.append("runner")

    variants = (model.get("message") or {}).get("variants") or []
    names = set()
    for i, v in enumerate(variants):
        name = str(v.get("name", ""))
        if not _VARIANT_NAME_RE.match(name) or name in names:
            errors.append(f"variants[{i}].name")
        names.add(name)
        text = v.get("text") or ""
        if not text.strip() or _has_heading_line(text):
            errors.append(f"variants[{i}].text")
        if _bad_media(v.get("image_paths") or [], image_exists):
            errors.append(f"variants[{i}].image_paths")

    text = (model.get("message") or {}).get("text") or ""
    if not text.strip():
        errors.append("message.text")
    # MESSAGE.md is parsed by a regex (shared byte-for-byte with the two
    # automations' own update_message.py) whose section capture stops at any
    # line starting with "##". A body containing such a line would be
    # silently truncated on the next load, so we block it here instead of
    # diverging the shared regex.
    elif any(line.lstrip().startswith("##") for line in text.splitlines()):
        errors.append("message.text")

    if _bad_media((model.get("message") or {}).get("image_paths") or [], image_exists):
        errors.append("message.image_paths")

    for i, slot in enumerate(model.get("slots", [])):
        if not _TIME_RE.match(str(slot.get("time", ""))):
            errors.append(f"slots[{i}].time")

        if slot.get("variant") and slot["variant"] not in names:
            errors.append(f"slots[{i}].variant")
        targets = slot.get("targets")
        if targets is not None and not (
            isinstance(targets, dict)
            and isinstance(targets.get("tags", []), list)
            and isinstance(targets.get("ids", []), list)
        ):
            errors.append(f"slots[{i}].targets")

        mode = slot.get("mode")
        if mode == "once":
            if not _iso_date(slot.get("date")):
                errors.append(f"slots[{i}].date")
        elif mode == "interval":
            if platform == "signal":
                errors.append(f"slots[{i}].mode")
            else:
                interval = slot.get("interval_days")
                if not isinstance(interval, int) or isinstance(interval, bool) or interval < 1:
                    errors.append(f"slots[{i}].interval_days")
                if slot.get("start") and not _iso_date(slot["start"]):
                    errors.append(f"slots[{i}].start")
        elif mode == "weekly":
            days = slot.get("days") or []
            if not days or any(str(d).lower() not in DAYS for d in days):
                errors.append(f"slots[{i}].days")
        else:
            errors.append(f"slots[{i}].mode")

    for i, recipient in enumerate(model.get("recipients", [])):
        rid = recipient.get("id")
        if rid is None or str(rid).strip() == "":
            errors.append(f"recipients[{i}].id")
        if recipient.get("type") not in TYPES:
            errors.append(f"recipients[{i}].type")
        if recipient.get("paused_until") and not _iso_date(recipient["paused_until"]):
            errors.append(f"recipients[{i}].paused_until")
        if not isinstance(recipient.get("bypass_threshold", False), bool):
            errors.append(f"recipients[{i}].bypass_threshold")
        tags = recipient.get("tags", [])
        if not isinstance(tags, list) or not all(isinstance(t, str) and t.strip() for t in tags):
            errors.append(f"recipients[{i}].tags")

    threshold = model.get("threshold")
    if not isinstance(threshold, int) or isinstance(threshold, bool) or threshold < 0:
        errors.append("threshold")

    pacing = model.get("pacing")
    if pacing:
        lo, hi = pacing.get("min_seconds", 0), pacing.get("max_seconds", 0)
        if not all(isinstance(x, (int, float)) and not isinstance(x, bool) and 0 <= x <= 3600
                   for x in (lo, hi)) or hi < lo:
            errors.append("pacing")
    if any(not _iso_date(d) for d in model.get("blackout_dates") or []):
        errors.append("blackout_dates")
    keep = model.get("keep_hours", 24)
    if type(keep) is not int or not 1 <= keep <= 7 * 24:
        errors.append("keep_hours")

    return errors
