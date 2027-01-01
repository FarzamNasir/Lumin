"""What Lumin understands from a description, and which recent stories fit it.

This is the first thing a visitor sees. The AI reads their words, and then chooses stories just
as it does for a real issue. These are two calls, because when one call did both, words from
the headlines slipped into the settings.

Someone who wrote nothing, or only picked suggestions, doesn't need the AI. And if it has no
time for the website, people can still sign up: the delivery job reads their words before their
first issue.
"""

import base64
import binascii
import hashlib
import hmac
import logging
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from lumin.db.models import Article, Section, Source, SourceKind
from lumin.db.usage import record_usage
from lumin.llm import LLM, LLMUnavailable, UnusableAnswer
from lumin.logs import safe_error
from lumin.matching.blocking import is_blocked
from lumin.matching.picker import Period, Ranked, choose, pick
from lumin.matching.profile import Profile, understand
from lumin.matching.shelf import Candidate, load_candidates
from lumin.topics import NEWS_TYPES, TOPICS
from lumin.website.limits import ai_is_free, allow
from lumin.website.services import Services
from lumin.website.words import closest

log = logging.getLogger(__name__)

RECENT = timedelta(days=3)
MAX_MATCHES = 5
MIN_FIT = 7  # a bit stricter than for an issue, which has more stories to choose from

TOPICS_BY_NAME = {name.casefold(): topic for topic, name in TOPICS.items()}
TYPES_BY_NAME = {name.casefold(): kind for kind, name in NEWS_TYPES.items()}


@dataclass(frozen=True)
class Match:
    story: int
    reason: str
    section: Section = Section.PERSONAL


@dataclass(frozen=True)
class Reading:
    profile: Profile
    is_read: bool = True  # if not, the profile only has the reader's words
    matches: tuple[Match, ...] = ()


def read_description(site: Services, who: str, wants: str, avoids: str) -> Reading:
    """Read what a visitor wrote, and find a few recent stories that they would get."""
    now = site.clock()
    simple = without_ai(wants, avoids)
    with site.sessions() as session, session.begin():
        stories = load_candidates(session, now - RECENT, now)
        may_ask = simple is None and _may_ask(site, session, "preview", who, now)
    if simple:
        return Reading(simple, matches=_examples(stories, simple, now, None))
    if may_ask:
        llm = site.new_llm()
        try:
            profile = understand(wants, avoids, llm)
            return Reading(profile, matches=_examples(stories, profile, now, llm))
        except LLMUnavailable as problem:
            log.warning("No preview from the AI (%s)", safe_error(problem))
        finally:
            _record(site, llm, "preview")
    return Reading(Profile(wants=wants, avoids=avoids), is_read=False)


def read_settings(site: Services, reader: str, wants: str, avoids: str) -> Reading:
    """The same for someone who changes their words later. They need no examples."""
    if simple := without_ai(wants, avoids):
        return Reading(simple)
    with site.sessions() as session, session.begin():
        may_ask = _may_ask(site, session, "reading", reader, site.clock())
    if may_ask:
        llm = site.new_llm()
        try:
            return Reading(understand(wants, avoids, llm))
        except LLMUnavailable as problem:
            log.warning("No new settings from the AI (%s)", safe_error(problem))
        finally:
            _record(site, llm, "profile")
    return Reading(Profile(wants=wants, avoids=avoids), is_read=False)


def without_ai(wants: str, avoids: str) -> Profile | None:
    """The settings for someone who wrote nothing, or only picked suggestions, one per line."""
    wanted, avoided = _lines(wants), _lines(avoids)
    if wanted - TOPICS_BY_NAME.keys() or avoided - TOPICS_BY_NAME.keys() - TYPES_BY_NAME.keys():
        return None
    return Profile(
        wants=wants,
        avoids=avoids,
        topics=tuple(t for name, t in TOPICS_BY_NAME.items() if name in wanted - avoided),
        blocked_topics=tuple(t for name, t in TOPICS_BY_NAME.items() if name in avoided),
        blocked_news_types=tuple(t for name, t in TYPES_BY_NAME.items() if name in avoided),
    )


def count_articles(session: Session, now: datetime) -> int:
    """How many articles the examples were chosen from."""
    return session.scalar(
        select(func.count(Article.id))
        .join(Source)
        .where(Source.kind != SourceKind.SIGNAL, Article.first_seen_at > now - RECENT)
    )


def _lines(text: str) -> set[str]:
    return {line.strip().casefold() for line in text.splitlines()} - {""}


def _examples(
    stories: Sequence[Candidate], profile: Profile, now: datetime, llm: LLM | None
) -> tuple[Match, ...]:
    """What the reader would get if their first issue were made now."""
    period = Period(now - RECENT, now, MAX_MATCHES)
    if llm is None:
        # Without the AI, the picker holds back for readers who wrote what to avoid, because
        # the settings can miss part of it. Here the settings are all that they said.
        picks = pick(stories, replace(profile, avoids=""), period, None)
    else:
        allowed = [story for story in stories if not is_blocked(story, profile)]
        best = [Ranked(story, 0, 0, 0) for story in closest(allowed, profile)]
        try:
            picks = choose(best, profile, period, llm, must_use_ai=True, min_fit=MIN_FIT)
        except (LLMUnavailable, UnusableAnswer) as problem:
            log.warning("No examples from the AI (%s)", safe_error(problem))
            return ()
    return tuple(Match(item.story.id, item.reason, item.section) for item in picks)


def _may_ask(site: Services, session: Session, action: str, who: str, now: datetime) -> bool:
    return (
        site.new_llm is not None and ai_is_free(session, now) and allow(session, action, who, now)
    )


def _record(site: Services, llm: LLM, purpose: str) -> None:
    with site.sessions() as session, session.begin():
        record_usage(session, llm, purpose)


# ── Keeping a reading in the page ───────────────────────────────────────────

_READING = TypeAdapter(Reading)


def seal(reading: Reading, secret: bytes) -> str:
    """The reading as text for a hidden field, signed, so that nobody can change it. This
    way, nothing about a visitor is stored before they sign up."""
    content = _READING.dump_json(reading)
    return base64.urlsafe_b64encode(_signature(content, secret) + content).decode()


def unseal(text: str, secret: bytes, wants: str, avoids: str) -> Reading | None:
    """The reading from a hidden field, if it is genuine and about these words."""
    try:
        data = base64.urlsafe_b64decode(text)
    except (ValueError, binascii.Error):
        return None
    signature, content = data[:32], data[32:]
    if not hmac.compare_digest(signature, _signature(content, secret)):
        return None
    try:
        reading = _READING.validate_json(content)
    except ValidationError:  # made by an earlier version of the website
        return None
    same_words = (reading.profile.wants, reading.profile.avoids) == (wants, avoids)
    return reading if same_words else None


def _signature(content: bytes, secret: bytes) -> bytes:
    return hmac.new(secret, b"reading " + content, hashlib.sha256).digest()
