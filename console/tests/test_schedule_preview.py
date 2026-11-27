from datetime import datetime

from console.schedule_preview import next_fires

# Friday 2026-08-07 10:00
NOW = datetime(2026, 8, 7, 10, 0)


def weekly(days, time="09:00", enabled=True):
    return {"time": time, "mode": "weekly", "days": days, "interval_days": None, "enabled": enabled}


def test_weekly_picks_the_next_matching_days():
    assert next_fires(weekly(["monday"]), NOW) == [
        "Mon 10 Aug 09:00",
        "Mon 17 Aug 09:00",
        "Mon 24 Aug 09:00",
    ]


def test_weekly_multiple_days_are_ordered():
    assert next_fires(weekly(["monday", "saturday"]), NOW) == [
        "Sat 08 Aug 09:00",
        "Mon 10 Aug 09:00",
        "Sat 15 Aug 09:00",
    ]


def test_weekly_today_later_today_counts():
    assert next_fires(weekly(["friday"], time="18:00"), NOW)[0] == "Fri 07 Aug 18:00"


def test_weekly_today_already_passed_skips_to_next_week():
    assert next_fires(weekly(["friday"], time="08:00"), NOW)[0] == "Fri 14 Aug 08:00"


def interval(n, time="12:00", start=None):
    return {"time": time, "mode": "interval", "days": None, "interval_days": n, "start": start, "enabled": True}


def test_interval_follows_the_calendar_from_its_start():
    # same sum as telegram-automation's scheduler.interval_due: a restart never moves it
    assert next_fires(interval(3, start="2026-08-06"), NOW) == [
        "Sun 09 Aug 12:00", "Wed 12 Aug 12:00", "Sat 15 Aug 12:00"]
    assert next_fires(interval(3, start="2026-08-07"), NOW)[0] == "Fri 07 Aug 12:00"   # later today
    assert next_fires(interval(3, time="08:00", start="2026-08-07"), NOW)[0] == "Mon 10 Aug 08:00"
    assert next_fires(interval(2, start="2026-09-01"), NOW)[0] == "Tue 01 Sep 12:00"   # not before its start


def test_interval_without_start_counts_from_calendar_day_zero():
    first = next_fires(interval(2), NOW, count=2)
    from datetime import datetime as dt
    days = [dt.strptime(f + " 2026", "%a %d %b %H:%M %Y").date().toordinal() for f in first]
    assert all(d % 2 == 0 for d in days) and days[1] - days[0] == 2
    assert next_fires(interval(1, time="14:00"), NOW)[0] == "Fri 07 Aug 14:00"
    assert next_fires(interval(1, time="08:00"), NOW)[0] == "Sat 08 Aug 08:00"


def test_one_off_fires_once_on_its_date():
    once = {"time": "09:00", "mode": "once", "date": "2026-08-20", "enabled": True}
    assert next_fires(once, NOW) == ["Thu 20 Aug 09:00"]
    assert next_fires({**once, "date": "2026-08-01"}, NOW) == []


def test_disabled_slot_has_no_fires():
    assert next_fires(weekly(["monday"], enabled=False), NOW) == []


def test_invalid_slot_returns_empty_rather_than_raising():
    assert next_fires(weekly(["monday"], time="nope"), NOW) == []
    assert next_fires(weekly([]), NOW) == []


def test_count_is_respected():
    assert len(next_fires(weekly(["monday"]), NOW, count=5)) == 5


def test_weekly_exact_now_is_excluded():
    assert next_fires(weekly(["friday"], time="10:00"), NOW)[0] == "Fri 14 Aug 10:00"


def test_malformed_interval_days_returns_empty():
    slot = {"time": "12:00", "mode": "interval", "days": None, "interval_days": "3", "enabled": True}
    assert next_fires(slot, NOW) == []


def test_upcoming_merges_slots_in_order_within_horizon():
    from console.schedule_preview import upcoming
    now = datetime(2026, 10, 12, 10, 0)  # a Monday
    slots = [
        {"time": "09:00", "mode": "weekly", "days": ["monday", "tuesday"], "enabled": True},
        {"time": "08:00", "mode": "weekly", "days": ["tuesday"], "enabled": True},
        {"time": "08:00", "mode": "weekly", "days": ["tuesday"], "enabled": False},
    ]
    got = upcoming(slots, now, days=7)
    assert [(e["slot"], e["at"]) for e in got] == [
        (1, "2026-10-13T08:00"),
        (0, "2026-10-13T09:00"),
        (0, "2026-10-19T09:00"),
    ]
