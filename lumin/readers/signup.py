"""From a form on the website to a confirmed reader.

Nobody gets an issue before they press a button on the page that their own email links to. What
the website says is the same for every address, so it never tells anyone who reads Lumin.
"""

import hashlib
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from lumin.db.models import Attempt, Subscriber, SubscriberStatus
from lumin.matching.profile import Profile
from lumin.readers import clean_name, save_profile, schedule_of, use_schedule
from lumin.readers.capacity import has_room
from lumin.schedule import Schedule, first_slot

LINK_LASTS = timedelta(hours=48)
# Someone who never confirms is forgotten this long after their link stopped working.
FORGET_SIGNUP_AFTER = timedelta(days=5)
# Longer than any of the website's limits looks back.
FORGET_ATTEMPTS_AFTER = timedelta(days=2)


@dataclass(frozen=True)
class SignUp:
    """What someone filled in, already checked."""

    email: str
    name: str
    schedule: Schedule
    profile: Profile
    needs_reading: bool = False  # the AI hasn't turned their words into settings yet


class Kind(StrEnum):
    CONFIRM = "confirm"
    ALREADY_A_READER = "already a reader"


@dataclass(frozen=True)
class Letter:
    """The email that a signup leads to. The token belongs in its link."""

    kind: Kind
    to: str
    name: str  # empty until they confirm, because someone else may have typed it
    token: str


def sign_up(session: Session, form: SignUp, now: datetime) -> Letter | None:
    """Remember a signup until it's confirmed. Returns the letter to send, if there is one."""
    # Two signups with the same address wait for each other here.
    session.execute(select(func.pg_advisory_xact_lock(func.hashtext(form.email))))
    reader = session.scalar(select(Subscriber).where(Subscriber.email == form.email))
    match reader and reader.status:
        case SubscriberStatus.BLOCKED:
            return None  # email to them bounced, or they reported it as spam
        case SubscriberStatus.ACTIVE | SubscriberStatus.WAITLIST:
            # Anyone can type this address, so nothing changes for the reader.
            return Letter(Kind.ALREADY_A_READER, reader.email, reader.name, reader.manage_token)
        case None:
            reader = Subscriber(email=form.email, manage_token=secrets.token_urlsafe(32))
            session.add(reader)

    reader.status = SubscriberStatus.PENDING
    reader.name = clean_name(form.name)
    use_schedule(reader, form.schedule)
    letter = new_link(reader, now)
    session.flush()
    save_profile(session, reader, form.profile, needs_reading=form.needs_reading)
    return letter


def new_link(reader: Subscriber, now: datetime) -> Letter:
    """A fresh confirmation link. Earlier ones stop working."""
    token = secrets.token_urlsafe(32)
    reader.confirm_token_hash = _hash(token)
    reader.confirm_expires_at = now + LINK_LASTS
    return Letter(Kind.CONFIRM, reader.email, "", token)


def find_signup(session: Session, token: str) -> Subscriber | None:
    """The reader whose newest confirmation link has this token, even if it has expired."""
    return session.scalar(
        select(Subscriber).where(Subscriber.confirm_token_hash == _hash(token)).with_for_update()
    )


def has_expired(reader: Subscriber, now: datetime) -> bool:
    return reader.confirm_expires_at is None or reader.confirm_expires_at <= now


def start(session: Session, reader: Subscriber, now: datetime) -> bool:
    """Begin sending, with the first issue on the next morning, if there is room.

    Otherwise they wait, and the delivery job starts them as soon as there is. Used for
    someone who confirms, someone who comes back, and everyone on the waiting list.
    """
    # One at a time, so two readers can't both take the last place.
    session.execute(select(func.pg_advisory_xact_lock(func.hashtext("room for a reader"))))
    reader.confirmed_at = reader.confirmed_at or now
    schedule = schedule_of(reader)
    if has_room(session, schedule, now):
        reader.status, reader.next_send_at = SubscriberStatus.ACTIVE, first_slot(schedule, now)
    else:
        reader.status, reader.next_send_at = SubscriberStatus.WAITLIST, None
    session.flush()
    return reader.status is SubscriberStatus.ACTIVE


def start_waiting(session: Session, now: datetime) -> int:
    """Start everyone on the waiting list who fits now, in the order they confirmed."""
    waiting = session.scalars(
        select(Subscriber)
        .where(Subscriber.status == SubscriberStatus.WAITLIST)
        .order_by(Subscriber.confirmed_at, Subscriber.id)
    ).all()
    return sum(start(session, reader, now) for reader in waiting)


def forget_unfinished(session: Session, now: datetime) -> None:
    """Delete signups that were never confirmed, and old records of who tried what."""
    unfinished = (
        Subscriber.status == SubscriberStatus.PENDING,
        Subscriber.confirm_expires_at < now - FORGET_SIGNUP_AFTER,
    )
    # Someone who read Lumin before goes back to being someone who left.
    session.execute(
        update(Subscriber)
        .where(*unfinished, Subscriber.confirmed_at.is_not(None))
        .values(status=SubscriberStatus.UNSUBSCRIBED)
    )
    session.execute(delete(Subscriber).where(*unfinished, Subscriber.confirmed_at.is_(None)))
    session.execute(delete(Attempt).where(Attempt.occurred_at < now - FORGET_ATTEMPTS_AFTER))


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()
