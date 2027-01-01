"""The pages that look the same for everyone: the start page, an example issue and who made this.

The example is made from real stories of the last few days, in the same way as a real issue. The
database is asked for them once an hour at most. If it doesn't answer, the pages still work.
"""

import logging
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta

from fastapi import APIRouter, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from lumin.db.models import Section, SourceKind
from lumin.delivery.render import IssueContent, Item, render
from lumin.logs import safe_error
from lumin.matching.names import with_related
from lumin.matching.picker import Period, Pick, pick
from lumin.matching.profile import MAX_WORDS, Profile
from lumin.matching.shelf import load_candidates, load_trends
from lumin.newsroom.sources import SOURCES
from lumin.readers.capacity import has_room
from lumin.schedule import Frequency, Schedule, personal_story_limit
from lumin.website.pages import KEEP, KEEP_SHORTLY, STATIC, Site, message, page
from lumin.website.reading import RECENT, count_articles
from lumin.website.services import Services

log = logging.getLogger(__name__)
router = APIRouter()

EXAMPLE_WANTS = "New open models, AI agents, robots, chips"
EXAMPLE_NEVER = "Google"
EXAMPLE = Profile(
    topics=("open-models", "agents", "robotics", "chips"),
    blocked_terms=tuple(with_related([EXAMPLE_NEVER])),
)
NAMES_TO_BLOCK = ("Google", "Meta", "OpenAI", "Microsoft")

# For publishers with several feeds. Each of them counts as one source.
PUBLISHERS = {
    "Google AI": "Google",
    "Google Gemini": "Google",
    "Google Research": "Google",
    "IEEE Spectrum Robotics": "IEEE Spectrum",
}

LOOK_AGAIN = timedelta(hours=1)
LOOK_AGAIN_AFTER_A_PROBLEM = timedelta(minutes=1)

# The example is a real email, which brings its own look and is shown inside the start page.
EXAMPLE_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; "
    "form-action 'none'; frame-ancestors 'self'",
    "X-Robots-Tag": "noindex",
}


@dataclass(frozen=True)
class News:
    """The part of these pages that changes."""

    until: datetime  # when to look again
    works: bool = True
    articles: int = 0
    example: str = ""  # an email as HTML, empty if there's nothing to show
    has_room: bool = True  # if not, new readers join a waiting list


@router.get("/")
def start_page(request: Request, site: Site) -> Response:
    news = latest_news(site)
    return page(
        request,
        "home.html",
        headers=_keep(news),
        address=site.url,
        news=news,
        wants=EXAMPLE_WANTS,
        never=EXAMPLE_NEVER,
        names_to_block=[(name, with_related([name])) for name in NAMES_TO_BLOCK],
        sources=news_sources(),
        week=stories_by_day(),
        max_words=MAX_WORDS,
        site_key=site.bots.site_key if site.is_open else "",
    )


@router.get("/example")
def example_page(request: Request, site: Site) -> Response:
    news = latest_news(site)
    if not news.example:
        return message(
            request,
            "No example right now",
            "There are too few new stories for one, or they can't be reached. Please come back "
            "later.",
            status_code=503,
        )
    return HTMLResponse(news.example, headers=EXAMPLE_HEADERS | _keep(news))


@router.get("/about")
def about_page(request: Request) -> Response:
    return page(request, "about.html", headers={"Cache-Control": KEEP})


@router.get("/privacy")
def privacy_page(request: Request) -> Response:
    return page(request, "privacy.html", headers={"Cache-Control": KEEP})


@router.get("/robots.txt")
def robots() -> Response:
    return PlainTextResponse("User-agent: *\nDisallow: /example\n", headers={"Cache-Control": KEEP})


@router.get("/favicon.ico")
def favicon() -> Response:
    return FileResponse(STATIC / "icons" / "favicon.ico", headers={"Cache-Control": KEEP})


# ── What the start page shows ───────────────────────────────────────────────


def news_sources() -> dict[str, list[str]]:
    """The names of all news sources, by kind."""
    names: dict[str, dict[str, None]] = {}
    for source in SOURCES:
        if source.kind is not SourceKind.SIGNAL:
            name = source.name.partition(" (")[0]
            names.setdefault(source.kind.value, {})[PUBLISHERS.get(name, name)] = None
    return {kind: list(found) for kind, found in names.items()}


def stories_by_day() -> dict[Frequency, list[int]]:
    """The most stories that arrive on each day from Monday to Sunday, or 0 for no email."""
    monday = date(2027, 1, 4)
    days = [monday + timedelta(days=number) for number in range(7)]
    schedules = {frequency: Schedule(frequency, "UTC") for frequency in Frequency}
    return {
        frequency: [
            personal_story_limit(schedule, schedule.slot_on(day))
            if schedule.delivers_on(day)
            else 0
            for day in days
        ]
        for frequency, schedule in schedules.items()
    }


def latest_news(site: Services) -> News:
    now, kept = site.clock(), site.memory.get("news")
    if kept and now < kept.until:
        return kept
    try:
        with site.sessions() as session:
            news = News(
                until=now + LOOK_AGAIN,
                articles=count_articles(session, now),
                example=_example_issue(session, now, site.url),
                has_room=has_room(session, Schedule(Frequency.DAILY, "UTC"), now),
            )
    except SQLAlchemyError as problem:
        log.warning("The start page has no fresh news (%s)", safe_error(problem))
        until = now + LOOK_AGAIN_AFTER_A_PROBLEM
        news = replace(kept or News(until), until=until, works=False)
    site.memory["news"] = news
    return news


def _keep(news: News) -> dict[str, str]:
    return {"Cache-Control": KEEP if news.works else KEEP_SHORTLY}


def _example_issue(session: Session, now: datetime, url: str) -> str:
    # One without a summary is fine in an issue, but not much of an example.
    stories = [story for story in load_candidates(session, now - RECENT, now) if story.summary]
    trends = load_trends(session, now - RECENT, now)
    schedule = Schedule(Frequency.DAILY, "UTC")
    period = Period(now - RECENT, now, personal_story_limit(schedule, now))
    picks = pick(stories, EXAMPLE, period, None, trends)
    if not picks:
        return ""
    issue = IssueContent(
        to="",
        name="",
        day=now.date(),
        frequency=schedule.frequency,
        personal=_items(picks, Section.PERSONAL),
        big=_items(picks, Section.BIG_NEWS),
        trending=_items(picks, Section.TRENDING),
        manage_url=url,
        unsubscribe_url=url,
    )
    # The page around it stays where it is when someone opens a story.
    return render(issue).html.replace("<head>", '<head>\n<base target="_blank">', 1)


def _items(picks: list[Pick], section: Section) -> list[Item]:
    return [
        Item(
            headline=pick.story.headline,
            url=pick.story.url,
            summary=pick.story.summary,
            why_it_matters=pick.story.why_it_matters,
            reason=pick.reason,
        )
        for pick in picks
        if pick.section == section
    ]
