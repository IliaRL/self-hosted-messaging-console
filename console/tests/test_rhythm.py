"""The repeating schedule: found in plain send times, and turned back into them."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

SCHEDULE_JS = Path(__file__).parent.parent / "static" / "schedule.js"
EVERY_DAY = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


def run(expr):
    node = shutil.which("node")
    if not node:
        pytest.skip("needs node")
    script = f"{SCHEDULE_JS.read_text()}\nconsole.log(JSON.stringify({expr}));"
    return json.loads(subprocess.run([node, "-e", script], capture_output=True, text=True, check=True).stdout)


def slot(time, days=EVERY_DAY, **kw):
    return {"time": time, "mode": "weekly", "days": days, "interval_days": None, "enabled": True,
            "targets": None, "variant": None, "date": None, **kw}


def test_every_two_hours_plus_a_monday_extra():
    slots = [slot(f"{h:02d}:00") for h in range(8, 23, 2)] + [slot("09:00", ["monday"])]
    out = run(f"detectRhythm({json.dumps(slots)})")
    r = out["rhythm"]
    assert (r["every"], r["from"], r["to"], r["days"]) == (2, "08:00", "22:00", EVERY_DAY)
    assert r["idx"] == list(range(8))
    assert [s["time"] for s in out["rest"]] == ["09:00"]


def test_round_trip_hourly():
    r = {"every": 1, "from": "08:00", "to": "22:00", "days": EVERY_DAY, "enabled": True,
         "targets": None, "variant": None}
    slots = run(f"expandRhythm({json.dumps(r)})")
    assert [s["time"] for s in slots] == [f"{h:02d}:00" for h in range(8, 23)]
    back = run(f"detectRhythm(expandRhythm({json.dumps(r)}))")
    assert back["rest"] == [] and back["rhythm"]["every"] == 1 and back["rhythm"]["to"] == "22:00"


def test_off_step_end_and_outliers():
    r = {"every": 3, "from": "08:00", "to": "22:00", "days": EVERY_DAY, "enabled": True}
    assert run(f"rhythmTimes({json.dumps(r)})") == ["08:00", "11:00", "14:00", "17:00", "20:00"]
    # an extra daily 15:00 among a 2-hourly run stays separate; a repeated time too
    slots = [slot(t) for t in ["08:00", "10:00", "12:00", "15:00", "14:00", "10:00"]]
    out = run(f"detectRhythm({json.dumps(slots)})")
    assert out["rhythm"]["idx"] == [0, 1, 2, 4]
    assert [s["time"] for s in out["rest"]] == ["15:00", "10:00"]


def test_no_rhythm_when_too_few_or_mixed():
    two = [slot("09:00"), slot("12:00")]
    assert run(f"detectRhythm({json.dumps(two)}).rhythm") is None
    mixed = [slot("08:00"), slot("10:00", enabled=False), slot("12:00", variant="b")]
    assert run(f"detectRhythm({json.dumps(mixed)}).rhythm") is None


def test_a_time_the_rhythm_already_sends_is_covered():
    r = {"every": 1, "from": "01:00", "to": "23:00", "days": EVERY_DAY, "enabled": True,
         "targets": None, "variant": None}
    covered = lambda s: run(f"coveredBy({json.dumps(r)}, {json.dumps(s)})")
    assert covered(slot("10:00")) is True
    assert covered(slot("10:00", ["monday"])) is False
    assert covered(slot("10:30")) is False
    assert covered(slot("10:00", variant="b")) is False


def test_every_half_hour_round_trips_and_wins_over_hourly():
    r = {"every": 0.5, "from": "08:00", "to": "10:00", "days": EVERY_DAY, "enabled": True,
         "targets": None, "variant": None}
    assert run(f"rhythmTimes({json.dumps(r)})") == ["08:00", "08:30", "09:00", "09:30", "10:00"]
    back = run(f"detectRhythm(expandRhythm({json.dumps(r)}))")
    assert back["rest"] == [] and back["rhythm"]["every"] == 0.5 and back["rhythm"]["to"] == "10:00"
    # an hourly day with one extra half-past time stays hourly, the extra separate
    slots = [slot(f"{h:02d}:00") for h in range(8, 23)] + [slot("08:30")]
    out = run(f"detectRhythm({json.dumps(slots)})")
    assert out["rhythm"]["every"] == 1 and [s["time"] for s in out["rest"]] == ["08:30"]


def test_every_15_minutes_round_trips_all_day():
    r = {"every": 0.25, "from": "00:00", "to": "23:45", "days": EVERY_DAY, "enabled": True,
         "targets": None, "variant": None}
    times = run(f"rhythmTimes({json.dumps(r)})")
    assert len(times) == 96 and times[:3] == ["00:00", "00:15", "00:30"] and times[-1] == "23:45"
    back = run(f"detectRhythm(expandRhythm({json.dumps(r)}))")
    assert back["rest"] == [] and back["rhythm"]["every"] == 0.25 and back["rhythm"]["to"] == "23:45"
    # half-hourly stays half-hourly
    half = dict(r, every=0.5)
    assert run(f"detectRhythm(expandRhythm({json.dumps(half)}))")["rhythm"]["every"] == 0.5


def test_an_end_before_the_start_runs_into_the_next_morning():
    r = {"every": 1, "from": "08:00", "to": "03:00", "days": ["monday", "sunday"], "enabled": True,
         "targets": None, "variant": None}
    times = run(f"rhythmTimes({json.dumps(r)})")
    assert len(times) == 20 and times[0] == "08:00" and times[-5:] == ["23:00", "00:00", "01:00", "02:00", "03:00"]
    slots = run(f"expandRhythm({json.dumps(r)})")
    # after midnight: the day after each of its days (Sunday night runs into Monday)
    assert {s["time"]: s["days"] for s in slots}["01:00"] == ["tuesday", "monday"]
    assert {s["time"]: s["days"] for s in slots}["23:00"] == ["monday", "sunday"]
    back = run(f"detectRhythm(expandRhythm({json.dumps(r)}))")
    assert back["rest"] == [] and (back["rhythm"]["from"], back["rhythm"]["to"], back["rhythm"]["every"]) == ("08:00", "03:00", 1)
    assert sorted(back["rhythm"]["days"]) == ["monday", "sunday"]
    assert run(f"coveredBy({json.dumps(r)}, {json.dumps(slot('01:00', ['monday', 'tuesday']))})") is True
    assert run(f"coveredBy({json.dumps(r)}, {json.dumps(slot('01:00', ['monday', 'sunday']))})") is False


def test_every_day_overnight_round_trips_and_a_plain_day_is_unchanged():
    r = {"every": 2, "from": "20:00", "to": "04:00", "days": EVERY_DAY, "enabled": True,
         "targets": None, "variant": None}
    assert run(f"rhythmTimes({json.dumps(r)})") == ["20:00", "22:00", "00:00", "02:00", "04:00"]
    back = run(f"detectRhythm(expandRhythm({json.dumps(r)}))")["rhythm"]
    assert (back["from"], back["to"]) == ("20:00", "04:00")
    day = dict(r, **{"from": "08:00", "to": "22:00"})
    assert run(f"detectRhythm(expandRhythm({json.dumps(day)}))")["rhythm"]["to"] == "22:00"
