"""
scheduler.py — Translate a config-driven schedule definition into
`schedule` library jobs.

Each entry in ``config["schedule"]`` looks like:

    {
      "time":       "09:00",
      "days":       ["monday", "wednesday"],
      "message":    "Hello!",
      "image_path": null,
      "enabled":    true,
      "targets":    {"tags": ["core"], "ids": []},   (optional, see policy.py)
      "date":       "2026-12-24"                      (optional one-off)
    }
"""

from __future__ import annotations

import logging
from typing import Callable, List

import schedule

logger = logging.getLogger(__name__)

# Valid day names → the matching attribute on a schedule.Job object.
# This is used for validation only — a fresh schedule.every() call is made
# for every job registration so no Job objects are shared between jobs.
_VALID_DAYS = {
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
}


def register_jobs(
    cfg_schedule: List[dict],
    fire: Callable[[int, dict], None],
) -> int:
    """
    Register one `schedule` job per (slot, trigger day).

    Parameters
    ----------
    cfg_schedule:
        The ``schedule`` list from config.json.
    fire:
        ``fire(slot_index, slot)`` — sends the slot to its recipients, one
        after another (see main.make_fire_fn). Recipients are resolved at fire
        time, not here, so pacing and pauses apply to the whole send.

    Returns
    -------
    int
        Number of jobs registered.

    Notes
    -----
    A fresh ``schedule.every()`` call is made for **every** job registration.
    ``schedule.Job.do()`` appends *self* to the scheduler and ``.at()`` mutates
    the same object in place, so a reused Job object makes registrations
    overwrite each other and only the last one fires. KEEP IT HERE.

    A slot with a ``date`` is a one-off: it is registered daily and
    ``policy.fires_today`` lets it through only on that date.
    """
    job_count = 0

    for index, entry in enumerate(cfg_schedule):
        if not entry.get("enabled", True):
            logger.info("Skipping disabled schedule entry: %s", entry.get("time"))
            continue

        time_str: str = entry["time"]
        if entry.get("date"):
            triggers = ["day"]
        else:
            triggers = []
            for day_name in entry.get("days", list(_VALID_DAYS)):
                day_lower = day_name.lower()
                if day_lower not in _VALID_DAYS:
                    logger.warning("Unknown day '%s' in schedule — skipping.", day_name)
                    continue
                triggers.append(day_lower)

        for trigger in triggers:
            # Capture loop variables explicitly to avoid closure bugs.
            def make_job(_i: int = index, _slot: dict = entry) -> Callable[[], None]:
                def job() -> None:
                    fire(_i, _slot)

                return job

            getattr(schedule.every(), trigger).at(time_str).do(make_job())
            logger.debug("Registered job: send time %d, %s %s.", index + 1, trigger, time_str)
            job_count += 1

    return job_count
