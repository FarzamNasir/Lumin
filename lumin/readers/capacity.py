"""Whether there is room for one more reader, or for one more letter from the website.

Resend's free plan allows 100 emails a day and 3,000 a month, both counted in UTC. Issues come
first, so everything here looks ahead at the issues that active readers are going to get.
"""

from collections import Counter
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from lumin.db.models import Subscriber, SubscriberStatus
from lumin.db.usage import emails_sent
from lumin.readers import schedule_of
from lumin.schedule import PREPARE_AHEAD, Schedule

EMAILS_PER_DAY, EMAILS_PER_MONTH = 100, 3_000
# The most that issues may use of that. The rest is for confirmation emails.
ISSUES_PER_DAY, ISSUES_PER_MONTH = 90, 2_850
# On Groq's free plan, the AI can choose the stories for about this many issues a day. More
# readers than that go on a waiting list, because their issues would be chosen less well. On
# the paid plan this can be as high as ISSUES_PER_DAY.
ROOM_PER_DAY = 20


def has_room(
    session: Session, schedule: Schedule, now: datetime, *, besides: Subscriber | None = None
) -> bool:
    """Whether one more reader with this schedule fits, on every day of theirs."""
    load = _load(session, now, besides)
    days = _days(schedule, now)
    a_month = (load.total() + len(days)) * 31 / 7
    return max(load[day] for day in days) < ROOM_PER_DAY and a_month <= ISSUES_PER_MONTH


def can_switch(session: Session, reader: Subscriber, schedule: Schedule, now: datetime) -> bool:
    """Whether an active reader can change to this schedule. Fewer emails are always fine."""
    more_days = _days(schedule, now) - _days(schedule_of(reader), now)
    return not more_days or has_room(session, schedule, now, besides=reader)


def has_room_for_letter(session: Session, now: datetime) -> bool:
    """Whether a confirmation email can be sent without taking the place of an issue."""
    now = now.astimezone(UTC)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    tomorrow = today + timedelta(days=1)
    next_month = (today.replace(day=1) + timedelta(days=32)).replace(day=1)
    still_today = session.scalar(
        select(func.count()).where(
            Subscriber.status == SubscriberStatus.ACTIVE,
            Subscriber.next_send_at <= tomorrow + PREPARE_AHEAD,
        )
    )
    after_today = _load(session, now).total() / 7 * (next_month - tomorrow).days
    sent_this_month = emails_sent(session, today.replace(day=1))
    return (
        emails_sent(session, today) + still_today < EMAILS_PER_DAY
        and sent_this_month + still_today + after_today < EMAILS_PER_MONTH
    )


def _load(session: Session, now: datetime, besides: Subscriber | None = None) -> Counter[int]:
    """How many issues active readers get on each day of a normal week."""
    load: Counter[int] = Counter()
    for reader in session.scalars(
        select(Subscriber).where(Subscriber.status == SubscriberStatus.ACTIVE)
    ):
        if reader is not besides:
            load.update(_days(schedule_of(reader), now))
    return load


def _days(schedule: Schedule, now: datetime) -> set[int]:
    """The weekdays on which this schedule sends an issue. These are UTC days, like Resend's."""
    today = schedule.local_day(now)
    week = (today + timedelta(days=offset) for offset in range(1, 8))
    return {schedule.slot_on(day).weekday() for day in week if schedule.delivers_on(day)}
