"""The way in: describing what you want, seeing what Lumin makes of it, signing up, confirming.

Whatever address someone types, the answer looks the same. Only its owner finds out, by email,
whether it already gets Lumin.
"""

import logging
import uuid
from typing import Annotated

from fastapi import APIRouter, Form, Request, Response
from fastapi.responses import RedirectResponse

from lumin.db.models import Section, SubscriberStatus, Usage
from lumin.delivery.letters import already_signed_up, confirmation
from lumin.delivery.mailer import MailerUnavailable, QuotaReached, Rejected
from lumin.matching.profile import MAX_WISHES, MAX_WORDS, Profile
from lumin.matching.shelf import load_stories
from lumin.readers import next_arrival, schedule_of
from lumin.readers.capacity import has_room, has_room_for_letter
from lumin.readers.signup import (
    Kind,
    Letter,
    SignUp,
    find_signup,
    has_expired,
    new_link,
    sign_up,
    start,
)
from lumin.schedule import Frequency, Schedule
from lumin.topics import TOPICS
from lumin.website.bots import Verdict
from lumin.website.forms import WEEKDAYS, SignupForm
from lumin.website.limits import allow, scramble
from lumin.website.pages import (
    PRIVATE_TO_RETURN_TO,
    Site,
    Token,
    address_of,
    message,
    moment,
    page,
    visitor,
)
from lumin.website.reading import (
    Reading,
    count_articles,
    read_description,
    seal,
    unseal,
    without_ai,
)
from lumin.website.services import Services
from lumin.website.timezones import choices, city_of

log = logging.getLogger(__name__)
router = APIRouter()

HOME = ("/", "Back to the start")


@router.post("/preview")
def preview(request: Request, site: Site, form: Annotated[SignupForm, Form()]) -> Response:
    if refusal := _refuse(request, site, form.person):
        return refusal
    reading = read_description(site, visitor(request, site), form.wants, form.avoids)
    return _preview_page(request, site, reading, form)


@router.post("/signup")
def signup(request: Request, site: Site, form: Annotated[SignupForm, Form()]) -> Response:
    reading = unseal(form.reading, site.secret, form.wants, form.avoids)
    if reading is None:  # they changed their words after Lumin read them
        simple = without_ai(form.wants, form.avoids)
        unread = Profile(wants=form.wants, avoids=form.avoids)
        reading = Reading(simple) if simple else Reading(unread, is_read=False)
    address, schedule = form.address, form.schedule()
    if address is None or schedule is None:
        return _preview_page(request, site, reading, form, form.problems())
    if refusal := _refuse(request, site, form.person):
        return refusal

    now = site.clock()
    wanted = SignUp(address, form.name, schedule, reading.profile, not reading.is_read)
    with site.sessions() as session, session.begin():
        if not allow(session, "signup", visitor(request, site), now):
            return message(
                request,
                "That's a lot of signups",
                "Lumin accepts a few an hour from one connection. Please try again later.",
                status_code=429,
            )
        if not has_room_for_letter(session, now):
            return _no_more_email(request)
        starts_soon = has_room(session, schedule, now)
        letter = None
        if allow(session, "letter", scramble(site.secret, address), now):
            letter = sign_up(session, wanted, now)
    return _send(request, site, letter, starts_soon) or _check_inbox(request, address, starts_soon)


@router.get("/preview")
@router.get("/signup")
def start_over() -> Response:
    """These pages only exist as the answer to a form."""
    return RedirectResponse("/", status_code=303)


@router.get("/confirm/{token}")
def confirm_page(request: Request, site: Site, token: Token) -> Response:
    """Changes nothing yet, because programs that check emails for viruses open every link."""
    now = site.clock()
    with site.sessions() as session, session.begin():
        reader = find_signup(session, token)
        if reader is None:
            return message(
                request,
                "This link doesn't work",
                "It may have been cut off, or a newer one has replaced it. Use the link in your "
                "newest email from Lumin, or sign up again.",
                status_code=404,
                link=HOME,
            )
        arrival = next_arrival(session, reader, now)
        is_first = reader.covered_until is None
    settings = (f"/manage/{reader.manage_token}", "Open your settings")
    match reader.status:
        case SubscriberStatus.PENDING if has_expired(reader, now):
            return message(
                request,
                "This link has expired",
                "It worked for 48 hours. Lumin can send a new one to the same address.",
                button=(f"/confirm/{token}/again", "Send a new link"),
            )
        case SubscriberStatus.PENDING:
            return message(
                request,
                "One last step",
                f"Confirm that Lumin may write to {reader.email}.",
                button=(f"/confirm/{token}", "Confirm my address"),
            )
        case SubscriberStatus.ACTIVE:
            return message(
                request,
                "You're in",
                f"Your {'first' if is_first else 'next'} issue arrives on "
                f"{moment(arrival, reader.timezone)}, {city_of(reader.timezone)} time.",
                link=settings,
                time="day",
            )
        case SubscriberStatus.WAITLIST:
            return message(
                request,
                "You're on the waiting list",
                "Lumin is full right now. Your first issue comes as soon as there's room, and "
                "you don't need to do anything for it.",
                link=settings,
            )
    return RedirectResponse(settings[0], status_code=303)


@router.post("/confirm/{token}")
def confirm(site: Site, token: Token) -> Response:
    now = site.clock()
    with site.sessions() as session, session.begin():
        reader = find_signup(session, token)
        if reader and reader.status is SubscriberStatus.PENDING and not has_expired(reader, now):
            start(session, reader, now)
    return RedirectResponse(f"/confirm/{token}", status_code=303)


@router.post("/confirm/{token}/again")
def confirm_again(request: Request, site: Site, token: Token) -> Response:
    now = site.clock()
    with site.sessions() as session, session.begin():
        reader = find_signup(session, token)
        if reader is None or reader.status is not SubscriberStatus.PENDING:
            return RedirectResponse(f"/confirm/{token}", status_code=303)
        if not has_room_for_letter(session, now):
            return _no_more_email(request)
        address, starts_soon = reader.email, has_room(session, schedule_of(reader), now)
        letter = None
        if allow(session, "letter", scramble(site.secret, address), now):
            letter = new_link(reader, now)
    return _send(request, site, letter, starts_soon) or _check_inbox(request, address, starts_soon)


# ── Parts ───────────────────────────────────────────────────────────────────


def _preview_page(
    request: Request,
    site: Services,
    reading: Reading,
    form: SignupForm,
    problems: dict[str, str] | None = None,
) -> Response:
    now = site.clock()
    with site.sessions() as session:
        found = load_stories(session, [match.story for match in reading.matches])
        articles = count_articles(session, now)
        starts_soon = has_room(session, Schedule(Frequency.DAILY, "UTC"), now)
    stories = {story.id: story for story in found}
    examples: dict[Section, list] = {section: [] for section in Section}
    for match in reading.matches:
        if match.story in stories:
            examples[match.section].append((stories[match.story], match.reason))
    return page(
        request,
        "preview.html",
        422 if problems else 200,
        PRIVATE_TO_RETURN_TO,
        profile=reading.profile,
        is_read=reading.is_read,
        is_full=len(reading.profile.wishes) >= MAX_WISHES,
        reading=seal(reading, site.secret),
        personal=examples[Section.PERSONAL],
        big=examples[Section.BIG_NEWS],
        articles=articles,
        has_room=starts_soon,
        form=form,
        problems=problems or {},
        zones=choices(now),
        weekdays=WEEKDAYS,
        max_words=MAX_WORDS,
        topics=TOPICS.values(),
        site_key=site.bots.site_key,
    )


def _refuse(request: Request, site: Services, token: str) -> Response | None:
    """The page to show instead, unless this is a person and signing up is possible."""
    if not site.is_open:
        return message(
            request,
            "Signing up isn't possible yet",
            "Lumin is still being set up. Please come back in a few days.",
            status_code=503,
        )
    match site.bots.judge(token, address_of(request)):
        case Verdict.PERSON:
            return None
        case Verdict.USED:
            return message(
                request,
                "This form was already sent",
                "If you've just signed up, your confirmation email is on its way. Otherwise the "
                "page was open for too long: go back, reload it and send it once more.",
                status_code=409,
                link=HOME,
            )
        case Verdict.UNKNOWN:
            return message(
                request,
                "The bot check isn't answering",
                "Lumin uses Cloudflare to keep programs from signing people up, and it can't be "
                "reached right now. Please go back and try again in a few minutes.",
                status_code=503,
            )
    return message(
        request,
        "The bot check didn't work",
        "Please go back, reload the page and try once more. If your browser blocks scripts, "
        "allow challenges.cloudflare.com for this page.",
        status_code=403,
        link=HOME,
    )


def _send(
    request: Request, site: Services, letter: Letter | None, starts_soon: bool
) -> Response | None:
    """Send the letter, if there is one. Returns a page only if that didn't work."""
    if letter is None:
        return None
    if letter.kind is Kind.CONFIRM:
        email = confirmation(letter.to, f"{site.url}/confirm/{letter.token}", starts_soon)
    else:
        email = already_signed_up(letter.to, letter.name, f"{site.url}/manage/{letter.token}")
    try:
        site.mailer.send(email, key=f"letter/{uuid.uuid4()}")
    except QuotaReached:
        return _no_more_email(request)
    except Rejected as problem:
        log.warning("Resend refused a letter: %s", problem)
        return message(
            request,
            "That address didn't work",
            "The email service refused it. Please go back and check the spelling.",
            status_code=422,
        )
    except MailerUnavailable as problem:
        log.warning("A letter could not be sent: %s", problem)
        return message(
            request,
            "The email couldn't be sent",
            "It isn't your fault. Please go back and try again in a few minutes.",
            status_code=503,
        )
    with site.sessions() as session, session.begin():
        session.add(Usage(provider="resend", purpose="letter"))
    return None


def _check_inbox(request: Request, address: str, starts_soon: bool) -> Response:
    """The same for every address, and true even if Lumin may not write to it."""
    press = f"Press the button in the email to {address} within 48 hours"
    return message(
        request,
        "Check your inbox",
        f"{press}, and your first issue arrives the next morning at 8."
        if starts_soon
        else f"{press} to join the waiting list. Lumin is full right now, and your first issue "
        "comes as soon as there's room.",
        "Nothing there after a few minutes? Look in your spam folder, or go back and check the "
        "address.",
    )


def _no_more_email(request: Request) -> Response:
    return message(
        request,
        "Lumin can't send more email today",
        "It runs on a free plan with a daily limit, and today's is used up. Please come back "
        "tomorrow.",
        status_code=503,
    )
