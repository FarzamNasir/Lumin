"""The rules behind signing up, without the website around them."""

import threading
from datetime import UTC, datetime, timedelta

import pytest
from alembic import command
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from lumin.db.models import (
    Attempt,
    Preferences,
    Subscriber,
    SubscriberStatus,
    Usage,
)
from lumin.db.session import make_engine
from lumin.matching.profile import Profile
from lumin.readers import capacity, profile_of, schedule_of, stop
from lumin.readers.capacity import can_switch, has_room, has_room_for_letter
from lumin.readers.signup import (
    LINK_LASTS,
    Kind,
    SignUp,
    find_signup,
    forget_unfinished,
    has_expired,
    sign_up,
    start,
    start_waiting,
)
from lumin.schedule import Frequency, Schedule
from tests.conftest import alembic_config

DAILY, WEEKDAYS, WEEKLY = Frequency.DAILY, Frequency.WEEKDAYS, Frequency.WEEKLY
PENDING, WAITLIST, ACTIVE, UNSUBSCRIBED, BLOCKED = SubscriberStatus
NOW = datetime(2027, 1, 8, 12, tzinfo=UTC)  # a Friday
KARACHI = Schedule(DAILY, "Asia/Karachi")
ROBOTS = Profile(wants="robots", wishes=("robots",))


def form(email="sam@x.test", name="Sam", schedule=KARACHI, profile=ROBOTS, **changes) -> SignUp:
    return SignUp(email, name, schedule, profile, **changes)


def reader(session, email="sam@x.test") -> Subscriber:
    return session.scalars(select(Subscriber).where(Subscriber.email == email)).one()


def fill(session, count, schedule=KARACHI, status=ACTIVE, prefix="other"):
    """This many readers who already get issues."""
    for number in range(count):
        session.add(
            Subscriber(
                email=f"{prefix}{number}@y.test",
                name="",
                timezone=schedule.timezone,
                frequency=schedule.frequency,
                weekly_day=schedule.weekly_day,
                status=status,
                next_send_at=NOW + timedelta(hours=15) if status is ACTIVE else None,
                manage_token=f"{prefix}-{number}",
            )
        )
    session.flush()


# ── Signing up ──────────────────────────────────────────────────────────────


def test_nobody_gets_issues_before_they_confirm(session):
    letter = sign_up(session, form(name="  Sam   Vimes "), NOW)
    saved = reader(session)
    assert (letter.kind, letter.to) == (Kind.CONFIRM, "sam@x.test")
    assert letter.name == ""  # maybe it isn't their name, or even their address
    assert (saved.status, saved.next_send_at, saved.name) == (PENDING, None, "Sam Vimes")
    assert schedule_of(saved) == KARACHI
    assert profile_of(session, saved) == ROBOTS


def test_the_link_is_not_stored(session):
    """Someone who reads the database can't confirm an address that isn't theirs."""
    letter = sign_up(session, form(), NOW)
    row = session.execute(text("SELECT to_jsonb(subscribers)::text FROM subscribers")).scalar_one()
    assert len(letter.token) >= 40
    assert letter.token not in row


def test_the_link_confirms_the_right_person(session):
    sam, zoe = (sign_up(session, form(f"{name}@x.test"), NOW) for name in ("sam", "zoe"))
    assert find_signup(session, sam.token).email == "sam@x.test"
    assert find_signup(session, zoe.token).email == "zoe@x.test"
    assert find_signup(session, "made up") is None
    assert find_signup(session, "") is None


def test_the_link_expires(session):
    token = sign_up(session, form(), NOW).token
    saved = find_signup(session, token)
    assert not has_expired(saved, NOW + LINK_LASTS - timedelta(minutes=1))
    assert has_expired(saved, NOW + LINK_LASTS)


def test_signing_up_again_before_confirming_uses_the_newest_answers(session):
    first = sign_up(session, form(), NOW)
    chips, weekly = Profile(wants="chips"), Schedule(WEEKLY, "Europe/Paris", 2)
    second = sign_up(
        session, form(schedule=weekly, profile=chips, needs_reading=True), NOW + timedelta(hours=1)
    )
    assert find_signup(session, first.token) is None
    saved = find_signup(session, second.token)
    assert (schedule_of(saved), profile_of(session, saved)) == (weekly, chips)
    assert session.get(Preferences, saved.id).needs_reading


@pytest.mark.parametrize("status", [ACTIVE, WAITLIST])
def test_nobody_else_can_change_what_a_reader_gets(session, status):
    sign_up(session, form(), NOW)
    sam = reader(session)
    start(session, sam, NOW)
    if status is WAITLIST:
        sam.status, sam.next_send_at = WAITLIST, None
        session.flush()
    before = sam.next_send_at
    letter = sign_up(session, form(name="Eve", schedule=Schedule(WEEKLY, "UTC")), NOW)
    assert (letter.kind, letter.token) == (Kind.ALREADY_A_READER, sam.manage_token)
    assert letter.name == "Sam"
    assert (sam.name, sam.status, sam.next_send_at) == ("Sam", status, before)
    assert (schedule_of(sam), profile_of(session, sam)) == (KARACHI, ROBOTS)


def test_an_address_that_bounced_gets_no_more_email(session):
    fill(session, 1, status=BLOCKED, prefix="sam")
    assert sign_up(session, form("sam0@y.test"), NOW) is None
    assert reader(session, "sam0@y.test").status is BLOCKED


def test_someone_who_left_has_to_confirm_again(session):
    sign_up(session, form(), NOW)
    sam = reader(session)
    start(session, sam, NOW)
    manage_token = sam.manage_token
    stop(session, sam, UNSUBSCRIBED)
    letter = sign_up(session, form(), NOW + timedelta(days=30))
    assert (letter.kind, sam.status) == (Kind.CONFIRM, PENDING)
    assert sam.manage_token == manage_token  # the links in their old emails still work


# ── Starting ────────────────────────────────────────────────────────────────


def test_the_first_issue_comes_the_next_morning(session):
    sign_up(session, form(schedule=Schedule(WEEKLY, "Asia/Karachi")), NOW)
    assert start(session, reader(session), NOW)
    assert reader(session).status is ACTIVE
    assert reader(session).next_send_at == datetime(2027, 1, 9, 3, tzinfo=UTC)
    assert reader(session).confirmed_at == NOW


def test_readers_wait_when_lumin_is_full(session, monkeypatch):
    monkeypatch.setattr(capacity, "ROOM_PER_DAY", 3)
    fill(session, 3)
    sign_up(session, form(), NOW)
    assert not start(session, reader(session), NOW)
    assert (reader(session).status, reader(session).next_send_at) == (WAITLIST, None)
    assert start_waiting(session, NOW) == 0

    stop(session, reader(session, "other0@y.test"), UNSUBSCRIBED)
    tomorrow = NOW + timedelta(days=1)
    assert start_waiting(session, tomorrow) == 1
    assert reader(session).next_send_at == datetime(2027, 1, 10, 3, tzinfo=UTC)
    assert reader(session).confirmed_at == NOW


def test_the_waiting_list_is_first_come_first_served(session, monkeypatch):
    monkeypatch.setattr(capacity, "ROOM_PER_DAY", 1)
    for hours, name in enumerate(("first", "second", "third")):
        sign_up(session, form(f"{name}@x.test"), NOW)
        start(session, reader(session, f"{name}@x.test"), NOW + timedelta(hours=hours))
    stop(session, reader(session, "first@x.test"), UNSUBSCRIBED)
    assert start_waiting(session, NOW) == 1
    assert reader(session, "second@x.test").status is ACTIVE
    assert reader(session, "third@x.test").status is WAITLIST


def test_two_people_cannot_take_the_last_place(fresh_database, monkeypatch):
    monkeypatch.setattr(capacity, "ROOM_PER_DAY", 1)
    url = fresh_database("race")
    command.upgrade(alembic_config(url), "head")
    engine = make_engine(url)
    names = [f"r{number}@x.test" for number in range(4)]
    with Session(engine) as session, session.begin():
        for name in names:
            sign_up(session, form(name), NOW)

    ready = threading.Barrier(len(names))

    def confirm(email):
        with Session(engine) as session, session.begin():
            someone = reader(session, email)
            ready.wait()
            start(session, someone, NOW)

    threads = [threading.Thread(target=confirm, args=[name]) for name in names]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    with Session(engine) as session:
        active = select(func.count()).where(Subscriber.status == ACTIVE)
        assert session.scalar(active) == 1
    engine.dispose()


def test_two_signups_at_once_make_one_reader(fresh_database):
    url = fresh_database("twice")
    command.upgrade(alembic_config(url), "head")
    engine = make_engine(url)
    ready, letters = threading.Barrier(4), []

    def submit():
        with Session(engine) as session, session.begin():
            session.execute(text("SELECT 1"))
            ready.wait()
            letters.append(sign_up(session, form(), NOW))

    threads = [threading.Thread(target=submit) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    with Session(engine) as session:
        assert session.scalar(select(func.count()).select_from(Subscriber)) == 1
        assert sum(find_signup(session, letter.token) is not None for letter in letters) == 1
    engine.dispose()


# ── Room ────────────────────────────────────────────────────────────────────


def test_each_day_has_its_own_limit(session, monkeypatch):
    monkeypatch.setattr(capacity, "ROOM_PER_DAY", 2)
    fill(session, 2, Schedule(WEEKLY, "UTC", 6))  # Sundays are full now
    assert not has_room(session, Schedule(DAILY, "UTC"), NOW)
    assert not has_room(session, Schedule(WEEKLY, "UTC", 6), NOW)
    assert has_room(session, Schedule(WEEKLY, "UTC", 5), NOW)
    assert has_room(session, Schedule(WEEKDAYS, "UTC"), NOW)


def test_days_are_counted_in_utc_like_resend_does(session, monkeypatch):
    monkeypatch.setattr(capacity, "ROOM_PER_DAY", 1)
    # 8 am on Sunday in Auckland is 7 pm on Saturday in UTC.
    fill(session, 1, Schedule(WEEKLY, "Pacific/Auckland", 6))
    assert has_room(session, Schedule(WEEKLY, "UTC", 6), NOW)
    assert not has_room(session, Schedule(WEEKLY, "UTC", 5), NOW)


def test_the_month_has_a_limit_too(session, monkeypatch):
    monkeypatch.setattr(capacity, "ROOM_PER_DAY", 90)
    monkeypatch.setattr(capacity, "ISSUES_PER_MONTH", 100)
    fill(session, 2)  # 62 issues in a long month
    assert has_room(session, KARACHI, NOW)
    fill(session, 1, prefix="more")
    assert not has_room(session, KARACHI, NOW)
    assert has_room(session, Schedule(WEEKLY, "UTC"), NOW)


def test_only_active_readers_take_up_room(session, monkeypatch):
    monkeypatch.setattr(capacity, "ROOM_PER_DAY", 1)
    for status in (PENDING, WAITLIST, UNSUBSCRIBED, BLOCKED):
        fill(session, 3, status=status, prefix=status.value)
    assert has_room(session, KARACHI, NOW)


def test_a_full_lumin_still_lets_readers_ask_for_less(session, monkeypatch):
    monkeypatch.setattr(capacity, "ROOM_PER_DAY", 2)
    fill(session, 2, Schedule(WEEKDAYS, "UTC"))
    sam = reader(session, "other0@y.test")
    assert can_switch(session, sam, Schedule(WEEKLY, "UTC", 0), NOW)
    assert can_switch(session, sam, Schedule(WEEKDAYS, "UTC"), NOW)
    assert can_switch(session, sam, Schedule(DAILY, "UTC"), NOW)  # the weekend has room
    fill(session, 2, Schedule(WEEKLY, "UTC", 6), prefix="weekly")
    assert not can_switch(session, sam, Schedule(DAILY, "UTC"), NOW)


@pytest.mark.parametrize(
    ("sent", "readers", "fits"), [(97, 2, True), (98, 2, False), (99, 0, True)]
)
def test_letters_never_take_the_place_of_an_issue(session, sent, readers, fits):
    session.add(Usage(provider="resend", purpose="issue", requests=sent, occurred_at=NOW))
    fill(session, readers)  # their issues are handed to Resend before midnight, or just after
    session.execute(text("UPDATE subscribers SET next_send_at = '2027-01-09T02:59Z'"))
    assert has_room_for_letter(session, NOW) is fits


def test_letters_look_ahead_to_the_end_of_the_month(session):
    fill(session, 10)  # ten a day for the 23 days that are left, and ten more before then
    earlier = NOW - timedelta(days=3)
    session.add(Usage(provider="resend", purpose="issue", requests=2759, occurred_at=earlier))
    session.flush()
    assert has_room_for_letter(session, NOW)
    session.add(Usage(provider="resend", purpose="letter", occurred_at=earlier))
    session.flush()
    assert not has_room_for_letter(session, NOW)


# ── Tidying up ──────────────────────────────────────────────────────────────


def test_unfinished_signups_are_forgotten(session):
    sign_up(session, form("never@x.test"), NOW)
    sign_up(session, form("recent@x.test"), NOW + timedelta(days=5))
    sign_up(session, form("reader@x.test"), NOW)
    start(session, reader(session, "reader@x.test"), NOW)
    sign_up(session, form("back@x.test"), NOW)
    start(session, reader(session, "back@x.test"), NOW)
    stop(session, reader(session, "back@x.test"), UNSUBSCRIBED)
    sign_up(session, form("back@x.test"), NOW)  # but then never confirms

    forget_unfinished(session, NOW + timedelta(days=8))
    session.expire_all()
    left = dict(session.execute(select(Subscriber.email, Subscriber.status)).all())
    assert left == {"recent@x.test": PENDING, "reader@x.test": ACTIVE, "back@x.test": UNSUBSCRIBED}


def test_records_of_attempts_are_short_lived(session):
    for days in (1, 3):
        when = NOW - timedelta(days=days)
        session.add(Attempt(action="signup", who="scrambled", occurred_at=when))
    session.flush()
    forget_unfinished(session, NOW)
    assert session.scalars(select(Attempt.occurred_at)).all() == [NOW - timedelta(days=1)]
