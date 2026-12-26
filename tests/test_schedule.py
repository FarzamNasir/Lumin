from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo, available_timezones

import pytest

from lumin.schedule import (
    MAX_COVERAGE,
    Frequency,
    Schedule,
    coverage_start,
    first_slot,
    is_too_late,
    next_slot,
    personal_story_limit,
)

DAILY, WEEKDAYS, WEEKLY = Frequency.DAILY, Frequency.WEEKDAYS, Frequency.WEEKLY


def utc(value: str) -> datetime:
    return datetime.fromisoformat(value).replace(tzinfo=UTC)


def local(slot: datetime, timezone: str) -> str:
    return slot.astimezone(ZoneInfo(timezone)).strftime("%a %d %b %H:%M")


def upcoming(schedule: Schedule, start: datetime, count: int) -> list[datetime]:
    """Follow a reader through several issues, preparing each one early."""
    slots = [first_slot(schedule, start)]
    while len(slots) < count:
        prepared_at = slots[-1] - timedelta(hours=3)
        slots.append(next_slot(schedule, prepared_at, last_slot=slots[-1]))
    return slots


# ── The three frequencies ───────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("frequency", "expected"),
    [
        (DAILY, "Sat 09 Jan 08:00"),
        (WEEKDAYS, "Mon 11 Jan 08:00"),
        (WEEKLY, "Sun 10 Jan 08:00"),
    ],
)
def test_next_slot_on_a_friday(frequency, expected):
    schedule = Schedule(frequency, "Asia/Karachi")
    slot = next_slot(schedule, utc("2027-01-08 10:00"))  # Friday 15:00 in Karachi
    assert local(slot, "Asia/Karachi") == expected


def test_same_day_when_the_hour_has_not_passed():
    schedule = Schedule(DAILY, "Asia/Karachi")
    assert next_slot(schedule, utc("2027-01-08 02:59")) == utc("2027-01-08 03:00")
    assert next_slot(schedule, utc("2027-01-08 03:00")) == utc("2027-01-09 03:00")


@pytest.mark.parametrize("day", range(7))
def test_weekly_arrives_on_the_chosen_day(day):
    schedule = Schedule(WEEKLY, "Europe/London", weekly_day=day)
    slot = next_slot(schedule, utc("2027-01-06 12:00"))
    assert slot.astimezone(ZoneInfo("Europe/London")).weekday() == day


# ── Time zones and clock changes ────────────────────────────────────────────


@pytest.mark.parametrize(
    ("timezone", "expected"),
    [
        ("Asia/Kolkata", "02:30"),  # half hour
        ("Asia/Kathmandu", "02:15"),  # quarter hour
        ("Asia/Tokyo", "23:00"),  # the previous day in UTC
        ("Pacific/Kiritimati", "18:00"),  # the furthest ahead
        ("Pacific/Pago_Pago", "19:00"),  # the furthest behind
    ],
)
def test_unusual_time_zones(timezone, expected):
    slot = next_slot(Schedule(DAILY, timezone), utc("2027-01-08 12:00"))
    assert slot.strftime("%H:%M") == expected
    assert local(slot, timezone).endswith("08:00")


@pytest.mark.parametrize(
    ("timezone", "before_change", "utc_hours"),
    [
        ("America/New_York", "2027-03-12 14:00", ["13:00", "12:00", "12:00"]),  # clocks go forward
        ("America/New_York", "2027-11-05 14:00", ["12:00", "13:00", "13:00"]),  # clocks go back
        ("Europe/London", "2027-03-26 14:00", ["08:00", "07:00", "07:00"]),
        ("Australia/Sydney", "2027-04-02 00:00", ["21:00", "22:00", "22:00"]),  # southern half
    ],
)
def test_stays_at_eight_when_clocks_change(timezone, before_change, utc_hours):
    slots = upcoming(Schedule(DAILY, timezone), utc(before_change), 3)
    assert [slot.strftime("%H:%M") for slot in slots] == utc_hours
    assert all(local(slot, timezone).endswith("08:00") for slot in slots)


def test_every_time_zone_for_a_full_year():
    """No reader anywhere ever gets the wrong hour, a wrong day or two issues in a day."""
    start = utc("2027-01-01 00:00")
    for name in sorted(available_timezones()):
        zone = ZoneInfo(name)
        for frequency, count in ((DAILY, 365), (WEEKDAYS, 261), (WEEKLY, 52)):
            schedule = Schedule(frequency, name)
            days = []
            for slot in upcoming(schedule, start, count):
                moment = slot.astimezone(zone)
                assert (moment.hour, moment.minute) == (8, 0), (name, slot)
                days.append(moment.date())
            assert len(set(days)) == count, name
            assert all(schedule.delivers_on(day) for day in days[1:]), name
            longest = {DAILY: 1, WEEKDAYS: 3, WEEKLY: 9}[frequency]
            assert max((b - a).days for a, b in zip(days, days[1:], strict=False)) <= longest


# ── New readers and changed settings ────────────────────────────────────────


@pytest.mark.parametrize("frequency", list(Frequency))
def test_first_issue_is_the_next_morning(frequency):
    schedule = Schedule(frequency, "Europe/London")
    slot = first_slot(schedule, utc("2027-01-08 15:00"))  # a Friday afternoon
    assert local(slot, "Europe/London") == "Sat 09 Jan 08:00"


@pytest.mark.parametrize(
    ("joined", "second_issue"),
    [
        ("2027-01-06 15:00", "Sun 10 Jan 08:00"),  # first issue Thursday, three days before
        ("2027-01-08 15:00", "Sun 17 Jan 08:00"),  # first issue Saturday, so skip one Sunday
    ],
)
def test_first_weekly_issue_is_not_too_thin(joined, second_issue):
    schedule = Schedule(WEEKLY, "Europe/London")
    first = first_slot(schedule, utc(joined))
    second = next_slot(schedule, first - timedelta(hours=3), last_slot=first)
    assert local(second, "Europe/London") == second_issue


def test_changing_time_zone_does_not_send_two_issues_in_a_day():
    last_slot = utc("2027-01-08 03:00")  # 8 am in Karachi
    moved = Schedule(DAILY, "America/New_York")
    slot = next_slot(moved, utc("2027-01-08 06:00"), last_slot=last_slot)
    assert local(slot, "America/New_York") == "Sat 09 Jan 08:00"


def test_changing_from_weekly_to_daily_starts_the_next_morning():
    last_slot = utc("2027-01-03 08:00")
    slot = next_slot(Schedule(DAILY, "Europe/London"), utc("2027-01-05 12:00"), last_slot)
    assert slot == utc("2027-01-06 08:00")


# ── Late jobs and coverage ──────────────────────────────────────────────────


def test_daily_is_dropped_when_late_but_weekly_is_not():
    slot = utc("2027-01-08 08:00")
    for frequency, dropped in ((DAILY, True), (WEEKDAYS, True), (WEEKLY, False)):
        schedule = Schedule(frequency, "UTC")
        assert not is_too_late(schedule, slot, slot + timedelta(hours=6))
        assert is_too_late(schedule, slot, slot + timedelta(hours=7)) is dropped


def test_after_an_outage_the_schedule_moves_on():
    missed = utc("2027-01-04 08:00")
    slot = next_slot(Schedule(DAILY, "UTC"), utc("2027-01-07 09:00"), last_slot=missed)
    assert slot == utc("2027-01-08 08:00")


@pytest.mark.parametrize("frequency", list(Frequency))
def test_issues_cover_every_moment(frequency):
    """No news falls into a gap between two issues, on any schedule."""
    schedule = Schedule(frequency, "America/New_York")
    slots = upcoming(schedule, utc("2027-03-01 00:00"), 12)
    covered_until = None
    for slot in slots:
        prepared_at = slot - timedelta(hours=3)
        start = coverage_start(schedule, slot, covered_until)
        if covered_until is not None:
            assert start == covered_until
        assert start < prepared_at
        covered_until = prepared_at


def test_first_issue_looks_back_far_enough():
    slot = utc("2027-01-08 08:00")
    assert coverage_start(Schedule(DAILY, "UTC"), slot, None) == slot - timedelta(days=3)
    assert coverage_start(Schedule(WEEKLY, "UTC"), slot, None) == slot - timedelta(days=7)


def test_coverage_has_a_limit():
    slot = utc("2027-03-01 08:00")
    start = coverage_start(Schedule(WEEKLY, "UTC"), slot, utc("2027-01-01 08:00"))
    assert start == slot - MAX_COVERAGE


@pytest.mark.parametrize(
    ("frequency", "slot", "limit"),
    [
        (DAILY, "2027-01-11 08:00", 6),  # a Monday
        (WEEKDAYS, "2027-01-11 08:00", 8),  # Monday includes the weekend
        (WEEKDAYS, "2027-01-12 08:00", 6),
        (WEEKLY, "2027-01-10 08:00", 10),
    ],
)
def test_story_limits(frequency, slot, limit):
    assert personal_story_limit(Schedule(frequency, "UTC"), utc(slot)) == limit


def test_monday_is_judged_in_the_readers_time_zone():
    monday_in_tokyo = utc("2027-01-10 23:00")  # still Sunday in UTC
    assert personal_story_limit(Schedule(WEEKDAYS, "Asia/Tokyo"), monday_in_tokyo) == 8


# ── Bad input ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("timezone", ["", "Mars/Olympus", "../../etc/passwd", "asia/karachi"])
def test_unknown_time_zones_are_refused(timezone):
    with pytest.raises(ValueError, match="time zone"):
        Schedule(DAILY, timezone)


def test_times_without_a_zone_are_refused():
    with pytest.raises(ValueError, match="time zone"):
        next_slot(Schedule(DAILY, "UTC"), datetime(2027, 1, 8, 8))  # noqa: DTZ001
