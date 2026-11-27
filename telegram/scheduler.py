"""
scheduler.py — Translate a config-driven schedule definition into
`schedule` library jobs.

Ported from signal-automation. The schedule entry shape is unchanged so the
"edit days/times in config.json" workflow is identical:

    {
      "time":       "09:00",
      "days":       ["monday", "wednesday"],
      "message":    "Hello!",
      "image_path": null,
      "enabled":    true,
      "targets":    {"tags": ["family"], "ids": []},   (optional, see policy.py)
      "date":       "2026-12-24"                        (optional one-off)
    }

or ``"interval_days": N`` (optionally ``"start": "YYYY-MM-DD"``, its first
day) instead of ``days``. Unlike the Signal version, an interval slot is
supported. It follows the calendar: every Nth day from ``start`` (or, without
one, from day 0 of the calendar), so a restart never moves it. One job is registered per (slot, trigger); the
fire callback resolves recipients at fire time (see main.Automation).
"""

from __future__ import annotations

import logging
from datetime import date
from typing import Callable, List

import schedule

logger = logging.getLogger(__name__)

# Valid day names. Validation only — a fresh schedule.every() call is made for
# every job registration so no Job objects are shared between jobs.
_VALID_DAYS = {
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
}


def interval_due(entry: dict, today: date) -> bool:
    """Whether an interval slot sends today. schedule.every(N).days counts from
    process start, and the automation restarts on every console save, so a
    2-day slot restarted daily never fired. The messaging console's preview
    (schedule_preview.py) does the same sum."""
    n = entry.get("interval_days") or 1
    try:
        anchor = date.fromisoformat(entry["start"]).toordinal() if entry.get("start") else 0
    except ValueError:
        anchor = 0
    days = today.toordinal() - anchor
    return days >= 0 and days % n == 0


def register_jobs(
    cfg_schedule: List[dict],
    fire: Callable[[int, dict], None],
    today: Callable[[], date] = date.today,
) -> int:
    """
    Register one `schedule` job per (slot, trigger).

    Parameters
    ----------
    cfg_schedule:
        The ``schedule`` list from config.json.
    fire:
        Synchronous ``fire(slot_index, slot)`` that enqueues the async send of
        that slot to its recipients. Defined in main.py.

    Returns
    -------
    int
        Number of jobs registered.

    Notes
    -----
    A fresh ``schedule.every()`` call is made for **every** job registration:
    ``schedule.Job.do()`` appends *self* to the scheduler and ``.at()``
    mutates the same object in place, so a reused Job object makes
    registrations overwrite each other and only the last one fires.
    KEEP IT HERE.

    A slot with a ``date`` is a one-off: it is registered daily and
    ``policy.fires_today`` lets it through only on that date.
    """
    job_count = 0

    for index, entry in enumerate(cfg_schedule):
        if not entry.get("enabled", True):
            logger.info("Skipping disabled schedule entry: %s", entry.get("time"))
            continue

        time_str: str = entry["time"]
        interval_days = entry.get("interval_days")

        if entry.get("date"):
            triggers = [("day", "daily")]
        elif interval_days:
            triggers = [(f"every-{interval_days}-days", "interval")]
        else:
            triggers = []
            for day_name in entry.get("days", list(_VALID_DAYS)):
                day_lower = day_name.lower()
                if day_lower not in _VALID_DAYS:
                    logger.warning("Unknown day '%s' in schedule — skipping.", day_name)
                    continue
                triggers.append((day_lower, "weekday"))

        for trigger_name, mode in triggers:
            # Capture loop variables explicitly to avoid closure bugs.
            def make_job(_i: int = index, _slot: dict = entry, _every: bool = mode == "interval") -> Callable[[], None]:
                def job() -> None:
                    if _every and not interval_due(_slot, today()):
                        return
                    fire(_i, _slot)

                return job

            # IMPORTANT: call schedule.every() fresh here (see Notes above).
            if mode in ("interval", "daily"):
                schedule.every().day.at(time_str).do(make_job())
            else:
                getattr(schedule.every(), trigger_name).at(time_str).do(make_job())

            logger.debug("Registered job: send time %d, %s %s.", index + 1, trigger_name, time_str)
            job_count += 1

    return job_count
