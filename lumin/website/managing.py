"""Pages for readers: their settings, unsubscribing and deleting their data.

There are no accounts. The secret link at the end of every issue opens these pages.
"""

import logging
import uuid
from collections.abc import Sequence
from dataclasses import replace
from typing import Annotated

from fastapi import APIRouter, Form, Request, Response
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from lumin.db.models import Subscriber, SubscriberStatus
from lumin.delivery.cancelling import cancel_issue
from lumin.delivery.mailer import MailerUnavailable
from lumin.matching.profile import MAX_WISHES, MAX_WORDS, Profile
from lumin.readers import (
    change_schedule,
    clean_name,
    is_unread,
    next_arrival,
    profile_of,
    save_profile,
    schedule_of,
    stop,
)
from lumin.readers.capacity import can_switch
from lumin.readers.signup import start
from lumin.website.forms import WEEKDAYS, SettingsForm
from lumin.website.joining import HOME
from lumin.website.pages import Site, Token, message, moment, page
from lumin.website.reading import read_settings
from lumin.website.services import Services
from lumin.website.timezones import choices, city_of, find_zone

log = logging.getLogger(__name__)
router = APIRouter()

READING = (SubscriberStatus.ACTIVE, SubscriberStatus.WAITLIST)

# What the page says after saving.
SAVED = {
    "all": "Saved.",
    "words": "Saved. Lumin will read your new words before your next issue.",
    "full": "Saved, except for the schedule. Lumin has no room for more emails on those days "
    "right now, so please try again later.",
}


@router.get("/manage/{token}")
def settings_page(request: Request, site: Site, token: Token, saved: str = "") -> Response:
    with site.sessions() as session:
        reader = _find(session, token)
        if reader is None:
            return _no_such_reader(request)
        if reader.status not in READING:
            return _not_reading(request, reader)
        profile = profile_of(session, reader)
        form = SettingsForm(
            wants=profile.wants,
            avoids=profile.avoids,
            frequency=reader.frequency.value,
            weekly_day=str(reader.weekly_day),
            timezone=reader.timezone,
            name=reader.name,
            big_news=profile.big_news,
            trends=profile.trends,
        )
        return _settings(request, site, session, reader, profile, form, note=SAVED.get(saved, ""))


@router.post("/manage/{token}")
def save_settings(
    request: Request, site: Site, token: Token, form: Annotated[SettingsForm, Form()]
) -> Response:
    schedule = form.schedule()
    with site.sessions() as session:
        reader = _find(session, token)
        if reader is None or reader.status not in READING:
            return RedirectResponse(f"/manage/{token}", status_code=303)
        old = profile_of(session, reader)
        if schedule is None:
            return _settings(request, site, session, reader, old, form, problems=form.problems())
    saved = "all"
    is_read = True
    profile = None
    if (form.wants, form.avoids) != (old.wants, old.avoids):
        reading = read_settings(site, str(reader.id), form.wants, form.avoids)
        is_read, profile = reading.is_read, reading.profile
        saved = "all" if is_read else "words"

    with site.sessions() as session, session.begin():
        reader = _find(session, token, lock=True)
        if reader is None or reader.status not in READING:
            return RedirectResponse(f"/manage/{token}", status_code=303)
        _save_words(session, reader, form, profile, is_read)
        reader.name = clean_name(form.name)
        if schedule != schedule_of(reader):
            if reader.status is SubscriberStatus.WAITLIST or can_switch(
                session, reader, schedule, site.clock()
            ):
                change_schedule(session, reader, schedule, site.clock())
            else:
                saved = "full"
    return RedirectResponse(f"/manage/{token}?saved={saved}", status_code=303)


@router.post("/manage/{token}/start")
def come_back(site: Site, token: Token) -> Response:
    with site.sessions() as session, session.begin():
        reader = _find(session, token, lock=True)
        if reader and reader.status is SubscriberStatus.UNSUBSCRIBED:
            start(session, reader, site.clock())
    return RedirectResponse(f"/manage/{token}", status_code=303)


@router.get("/unsubscribe/{token}")
def unsubscribe_page(request: Request, site: Site, token: Token) -> Response:
    """Changes nothing yet, because programs that check emails for viruses open every link."""
    with site.sessions() as session:
        reader = _find(session, token)
    if reader is None:
        return _no_such_reader(request)
    if reader.status not in (*READING, SubscriberStatus.PENDING):
        return _not_reading(request, reader)
    return message(
        request,
        "Unsubscribe from Lumin?",
        "You won't get any more issues. If they come too often or miss the point, you can also "
        "change them.",
        button=(f"/unsubscribe/{token}", "Unsubscribe"),
        link=(f"/manage/{token}", "Change your settings instead"),
    )


@router.post("/unsubscribe/{token}")
def unsubscribe(request: Request, site: Site, token: Token) -> Response:
    """For the button on the page, and for the one that mail apps show next to an email."""
    with site.sessions() as session, session.begin():
        reader = _find(session, token, lock=True)
        if reader is None:
            return _no_such_reader(request)
        waiting = _stop(session, reader)
    try:
        _cancel(site, waiting)
    except MailerUnavailable as problem:
        log.warning("The next delivery run has to cancel an issue: %s", problem)
    return _not_reading(request, reader)


@router.get("/manage/{token}/delete")
def delete_page(request: Request, site: Site, token: Token) -> Response:
    with site.sessions() as session:
        if _find(session, token) is None:
            return _no_such_reader(request)
    return message(
        request,
        "Delete everything about you?",
        "Lumin forgets your address, your settings and every issue you got, and stops writing to "
        "you. This can't be undone.",
        button=(f"/manage/{token}/delete", "Delete my data"),
        link=(f"/manage/{token}", "Keep it"),
    )


@router.post("/manage/{token}/delete")
def delete(request: Request, site: Site, token: Token) -> Response:
    with site.sessions() as session, session.begin():
        reader = _find(session, token, lock=True)
        if reader is None:
            return _no_such_reader(request)
        waiting = _stop(session, reader)
    try:
        # First, because afterwards nobody would know which emails to take back.
        _cancel(site, waiting)
    except MailerUnavailable as problem:
        log.warning("Deleting a reader has to wait: %s", problem)
        return message(
            request,
            "Not everything is deleted yet",
            "Lumin has stopped writing to you, but it couldn't take back an email that is already "
            "waiting to be sent. Please try again in a few minutes.",
            status_code=503,
            button=(f"/manage/{token}/delete", "Try again"),
        )
    with site.sessions() as session, session.begin():
        if reader := _find(session, token, lock=True):
            session.delete(reader)
    return message(
        request,
        "Your data is deleted",
        "Lumin knows nothing about you any more. The service that sends its emails keeps a record "
        "of them for 30 days, and then that is gone too.",
        link=HOME,
    )


# ── Parts ───────────────────────────────────────────────────────────────────


def _find(session: Session, token: str, *, lock: bool = False) -> Subscriber | None:
    query = select(Subscriber).where(Subscriber.manage_token == token)
    return session.scalar(query.with_for_update() if lock else query)


def _save_words(
    session: Session, reader: Subscriber, form: SettingsForm, new: Profile | None, is_read: bool
) -> None:
    profile, unread = profile_of(session, reader), is_unread(session, reader)
    if new is not None:
        profile, unread = new, not is_read
    save_profile(
        session,
        reader,
        replace(
            profile.without(set(form.shown) - set(form.kept)),
            big_news=form.big_news,
            trends=form.trends,
        ),
        needs_reading=unread,
    )


def _stop(session: Session, reader: Subscriber) -> list[uuid.UUID]:
    """Returns the issues to cancel. Someone whose email came back stays blocked."""
    if reader.status is SubscriberStatus.BLOCKED:
        return []
    return [issue.id for issue in stop(session, reader, SubscriberStatus.UNSUBSCRIBED)]


def _cancel(site: Services, issues: Sequence[uuid.UUID]) -> None:
    for issue_id in issues:
        if site.mailer is None:
            raise MailerUnavailable("RESEND_API_KEY is missing")
        cancel_issue(site.sessions, site.mailer, issue_id)


def _settings(
    request: Request,
    site: Services,
    session: Session,
    reader: Subscriber,
    profile: Profile,
    form: SettingsForm,
    *,
    note: str = "",
    problems: dict[str, str] | None = None,
) -> Response:
    now = site.clock()
    arrival = next_arrival(session, reader, now)
    zone = find_zone(form.timezone)
    return page(
        request,
        "settings.html",
        422 if problems else 200,
        token=reader.manage_token,
        email=reader.email,
        arrival=moment(arrival, reader.timezone) if arrival else "",
        city=city_of(reader.timezone),
        profile=profile,
        is_read=not is_unread(session, reader),
        is_full=len(profile.wishes) >= MAX_WISHES,
        form=form.model_copy(update={"timezone": zone.name if zone else ""}),
        note=note,
        problems=problems or {},
        zones=choices(now),
        weekdays=WEEKDAYS,
        max_words=MAX_WORDS,
    )


def _no_such_reader(request: Request) -> Response:
    return message(
        request,
        "This link doesn't work",
        "It may have been cut off. Use the link at the end of your newest issue. If you deleted "
        "your data, there's nothing left to change.",
        status_code=404,
        link=HOME,
    )


def _not_reading(request: Request, reader: Subscriber) -> Response:
    """For everyone who gets no issues now."""
    delete = (f"/manage/{reader.manage_token}/delete", "Delete my data")
    match reader.status:
        case SubscriberStatus.BLOCKED:
            return message(
                request,
                "Lumin has stopped writing to you",
                "An email to your address came back, or was reported as spam. If that was a "
                "mistake, get in touch through the About page.",
                link=delete,
            )
        case SubscriberStatus.PENDING:
            return message(
                request,
                "Confirm your address first",
                "The link for that is in your newest email from Lumin.",
                link=delete,
            )
    return message(
        request,
        "You've unsubscribed",
        "You won't get any more issues. Your settings are still here if you want to come back.",
        button=(f"/manage/{reader.manage_token}/start", "Start again"),
        link=delete,
    )
