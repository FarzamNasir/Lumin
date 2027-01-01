"""Works out when each reader's next issue is due, and what period it covers.

A "slot" is the exact moment an issue should arrive, in UTC. Every reader has
one upcoming slot, stored as `subscribers.next_send_at`. The delivery job only
looks at that value, so it never needs to know about frequencies or time zones.

Everything here is plain calculation: no database, no network and no clock.
"""

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from enum import StrEnum
from functools import lru_cache
from zoneinfo import ZoneInfo, available_timezones

DELIVERY_HOUR = 8
MONDAY, SUNDAY = 0, 6

# Issues are prepared this long before they are due.
PREPARE_AHEAD = timedelta(hours=3)

BIG_NEWS_LIMIT = 2

# Late daily issues are dropped after this long, because the next one is close.
MAX_LATENESS = timedelta(hours=6)

# Changing time zone must not produce two issues a few hours apart.
MIN_GAP = timedelta(hours=12)

# A weekly issue needs a few days of news. Without this, someone who joins on
# Friday would get their first issue on Saturday and a thin weekly on Sunday.
WEEKLY_MIN_GAP_DAYS = 3

# Longest period one issue may cover. The longest normal wait between weekly
# issues is just over nine days, caused by the rule above.
MAX_COVERAGE = timedelta(days=10)


class Frequency(StrEnum):
    DAILY = "daily"
    WEEKDAYS = "weekdays"
    WEEKLY = "weekly"


@dataclass(frozen=True)
class Schedule:
    """When a reader wants their email."""

    frequency: Frequency
    timezone: str
    weekly_day: int = SUNDAY  # 0 is Monday, 6 is Sunday. Only used for weekly.
    hour: int = DELIVERY_HOUR

    def __post_init__(self) -> None:
        if not is_valid_timezone(self.timezone):
            raise ValueError(f"Unknown time zone: {self.timezone!r}")
        if not MONDAY <= self.weekly_day <= SUNDAY:
            raise ValueError("weekly_day must be from 0 (Monday) to 6 (Sunday)")
        if not 0 <= self.hour <= 23:
            raise ValueError("hour must be from 0 to 23")

    def delivers_on(self, day: date) -> bool:
        match self.frequency:
            case Frequency.DAILY:
                return True
            case Frequency.WEEKDAYS:
                return day.weekday() < 5
            case Frequency.WEEKLY:
                return day.weekday() == self.weekly_day

    def local_day(self, moment: datetime) -> date:
        return _utc(moment).astimezone(ZoneInfo(self.timezone)).date()

    def slot_on(self, day: date) -> datetime:
        """The delivery moment on a local calendar day, in UTC."""
        local = datetime.combine(day, time(self.hour), tzinfo=ZoneInfo(self.timezone))
        return local.astimezone(UTC)


@lru_cache
def _timezones() -> frozenset[str]:
    return frozenset(available_timezones())  # reads many files, so do it once


def is_valid_timezone(name: str) -> bool:
    return name in _timezones()


def first_slot(schedule: Schedule, confirmed_at: datetime) -> datetime:
    """A new reader's first issue: the next delivery hour, whatever their frequency."""
    everyday = Schedule(Frequency.DAILY, schedule.timezone, hour=schedule.hour)
    return next_slot(everyday, confirmed_at)


def next_slot(schedule: Schedule, now: datetime, last_slot: datetime | None = None) -> datetime:
    """The next slot after `now`, keeping a sensible gap from the reader's last issue.

    Used after preparing an issue and whenever a reader changes their schedule.
    `last_slot` may be in the future, because issues are prepared early.
    """
    earliest = _utc(now)
    first_day = schedule.local_day(earliest)

    if last_slot is not None:
        last_slot = _utc(last_slot)
        if schedule.frequency is Frequency.WEEKLY:
            # Counted in calendar days, so a clock change can't shift the week.
            gap_ends = schedule.local_day(last_slot) + timedelta(days=WEEKLY_MIN_GAP_DAYS)
            first_day = max(first_day, gap_ends)
        else:
            earliest = max(earliest, last_slot + MIN_GAP)
            first_day = schedule.local_day(earliest)

    # Eight days always include the chosen weekday, even if today's hour has passed.
    for offset in range(8):
        day = first_day + timedelta(days=offset)
        slot = schedule.slot_on(day)
        if schedule.delivers_on(day) and slot > earliest:
            return slot
    raise AssertionError("every schedule has a slot within eight days")


def is_too_late(schedule: Schedule, slot: datetime, now: datetime) -> bool:
    """Whether a missed issue should be dropped. Weekly issues are always sent."""
    if schedule.frequency is Frequency.WEEKLY:
        return False
    return _utc(now) - _utc(slot) > MAX_LATENESS


def coverage_start(schedule: Schedule, slot: datetime, covered_until: datetime | None) -> datetime:
    """The start of the period an issue covers.

    `covered_until` is when the previous issue was *prepared*, not when it
    arrived. Issues are prepared up to three hours early, so using the arrival
    time would lose every story found in between.
    """
    slot = _utc(slot)
    if covered_until is None:
        return slot - timedelta(days=7 if schedule.frequency is Frequency.WEEKLY else 3)
    return max(_utc(covered_until), slot - MAX_COVERAGE)


def personal_story_limit(schedule: Schedule, slot: datetime) -> int:
    """The most personal stories an issue may contain. It is a limit, not a target."""
    if schedule.frequency is Frequency.WEEKLY:
        return 10
    if schedule.frequency is Frequency.WEEKDAYS and schedule.local_day(slot).weekday() == MONDAY:
        return 8  # covers the weekend
    return 6


def _utc(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        raise ValueError("Times must include a time zone")
    return moment.astimezone(UTC)
