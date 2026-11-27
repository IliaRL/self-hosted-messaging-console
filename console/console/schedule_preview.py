"""Next fire times for a slot, so a bad time or day is visible before apply.

Every kind follows the calendar: weekly slots by weekday, one-off slots on
their date, and Telegram's interval slots every Nth day from "start" (or from
day 0 of the calendar without one), the same sum as telegram-automation's
scheduler.interval_due, so a restart never moves them.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

_DAY_INDEX = {
    "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
    "friday": 4, "saturday": 5, "sunday": 6,
}

_FMT = "%a %d %b %H:%M"


def _parse_time(value: str) -> tuple[int, int] | None:
    try:
        hour, minute = str(value).split(":")
        hour, minute = int(hour), int(minute)
    except (ValueError, AttributeError):
        return None
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return hour, minute


def fire_times(slot: dict, now: datetime, count: int = 3) -> list[datetime]:
    if not slot.get("enabled", True):
        return []

    parsed = _parse_time(slot.get("time", ""))
    if parsed is None:
        return []
    hour, minute = parsed

    if slot.get("mode") == "once":
        try:
            at = datetime.combine(date.fromisoformat(str(slot.get("date"))), datetime.min.time()).replace(
                hour=hour, minute=minute)
        except ValueError:
            return []
        return [at] if at > now else []

    if slot.get("mode") == "interval":
        n = slot.get("interval_days")
        if not isinstance(n, int) or isinstance(n, bool) or n < 1:
            return []
        try:
            anchor = date.fromisoformat(slot["start"]).toordinal() if slot.get("start") else 0
        except (ValueError, TypeError):
            return []
        fires: list[datetime] = []
        day = max(now.date().toordinal(), anchor)
        day += (anchor - day) % n   # the first due day on or after it
        while len(fires) < count:
            at = datetime.combine(date.fromordinal(day), datetime.min.time()).replace(hour=hour, minute=minute)
            if at > now:
                fires.append(at)
            day += n
        return fires

    wanted = {_DAY_INDEX[str(d).lower()] for d in (slot.get("days") or []) if str(d).lower() in _DAY_INDEX}
    if not wanted:
        return []

    fires: list[datetime] = []
    cursor = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    for offset in range(0, 7 * (count + 1)):
        candidate = cursor + timedelta(days=offset)
        if candidate.weekday() in wanted and candidate > now:
            fires.append(candidate)
            if len(fires) == count:
                break

    return fires


def next_fires(slot: dict, now: datetime, count: int = 3) -> list[str]:
    return [f.strftime(_FMT) for f in fire_times(slot, now, count)]


def upcoming(slots: list[dict], now: datetime, days: int = 7) -> list[dict]:
    """Every fire across *slots* in the next *days*, soonest first, as
    {"slot": index, "at": ISO local time}. Interval slots carry the same
    from-service-start caveat as next_fires()."""
    horizon = now + timedelta(days=days)
    out = [
        {"slot": i, "at": f.isoformat(timespec="minutes")}
        for i, slot in enumerate(slots)
        for f in fire_times(slot, now, count=days + 1)
        if f <= horizon
    ]
    return sorted(out, key=lambda e: e["at"])
