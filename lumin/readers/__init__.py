"""Adding readers and changing what they get.

The website will use these functions too, so the rules are the same everywhere.
"""

import secrets
from dataclasses import asdict
from datetime import datetime

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from lumin.db.models import (
    Issue,
    IssueStatus,
    IssueStory,
    Preferences,
    Subscriber,
    SubscriberStatus,
)
from lumin.matching.profile import Profile
from lumin.schedule import Schedule, first_slot, next_slot


def schedule_of(reader: Subscriber) -> Schedule:
    return Schedule(reader.frequency, reader.timezone, reader.weekly_day, reader.send_hour)


def add_reader(
    session: Session, email: str, name: str, schedule: Schedule, profile: Profile, now: datetime
) -> Subscriber:
    """Add someone whose address is confirmed. Their first issue is the next morning."""
    reader = Subscriber(
        email=email.strip().lower(),
        name=" ".join(name.split())[:80],
        status=SubscriberStatus.ACTIVE,
        manage_token=secrets.token_urlsafe(32),
        confirmed_at=now,
        next_send_at=first_slot(schedule, now),
        **_columns(schedule),
    )
    session.add(reader)
    session.flush()
    save_profile(session, reader, profile)
    return reader


def save_profile(session: Session, reader: Subscriber, profile: Profile) -> None:
    values = {
        name: list(value) if isinstance(value, tuple) else value
        for name, value in asdict(profile).items()
    }
    session.merge(Preferences(subscriber_id=reader.id, **values))
    session.flush()


def profile_of(session: Session, reader: Subscriber) -> Profile:
    row = session.get(Preferences, reader.id)
    return Profile.from_preferences(row) if row else Profile()


def change_schedule(
    session: Session, reader: Subscriber, schedule: Schedule, now: datetime
) -> None:
    """Use a new schedule at once, with a sensible gap after their last issue."""
    for column, value in _columns(schedule).items():
        setattr(reader, column, value)
    if reader.status is SubscriberStatus.ACTIVE:
        reader.next_send_at = next_slot(schedule, now, last_sent_slot(session, reader))
    session.flush()


def stop(session: Session, reader: Subscriber, status: SubscriberStatus) -> list[Issue]:
    """Stop all emails to a reader. Returns the issues that Resend still has to cancel."""
    reader.status = status
    reader.next_send_at = None
    session.flush()
    waiting = select(Issue).where(
        Issue.subscriber_id == reader.id, Issue.status == IssueStatus.SCHEDULED
    )
    return list(session.scalars(waiting))


def last_sent_slot(session: Session, reader: Subscriber) -> datetime | None:
    return session.scalar(
        select(Issue.slot_at)
        .where(
            Issue.subscriber_id == reader.id,
            Issue.status.in_([IssueStatus.SCHEDULED, IssueStatus.DELIVERED]),
        )
        .order_by(Issue.slot_at.desc())
        .limit(1)
    )


def release_stories(session: Session, issue: Issue) -> None:
    """An issue that never went out must not stop its stories from being sent later."""
    session.execute(delete(IssueStory).where(IssueStory.issue_id == issue.id))


def _columns(schedule: Schedule) -> dict[str, object]:
    return {
        "frequency": schedule.frequency,
        "timezone": schedule.timezone,
        "weekly_day": schedule.weekly_day,
        "send_hour": schedule.hour,
    }
