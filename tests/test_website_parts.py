"""The parts behind the pages: time zones, limits, the bot check, addresses and finding stories."""

import json
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs
from zoneinfo import ZoneInfo, available_timezones

import httpx
import numpy as np
import pytest
from sqlalchemy import func, select

from lumin.config import get_settings
from lumin.db.models import Attempt, Usage
from lumin.matching.profile import Profile
from lumin.matching.shelf import Candidate
from lumin.readers import add_reader
from lumin.schedule import Frequency, Schedule
from lumin.website.bots import BotCheck, Verdict
from lumin.website.forms import ScheduleForm, SignupForm
from lumin.website.limits import (
    AI_TOKENS,
    LIMITS,
    TOKENS_PER_ISSUE,
    TOKENS_PER_PREVIEW,
    WEBSITE_CALLS,
    WEBSITE_TOKENS,
    ai_is_free,
    allow,
    same_visitor,
    scramble,
)
from lumin.website.reading import Match, Reading, seal, unseal, without_ai
from lumin.website.services import get_services
from lumin.website.timezones import choices, city_of, find_zone, offset, regions
from lumin.website.words import ALWAYS, LIMIT, closest
from tests.conftest import ROOT

DAILY = Schedule(Frequency.DAILY, "UTC")
NOW = datetime(2027, 1, 8, 12, tzinfo=UTC)
HOUR, DAY = timedelta(hours=1), timedelta(days=1)


# ── Time zones ──────────────────────────────────────────────────────────────


def test_every_time_zone_works_and_is_there_once():
    names = [zone.name for zones in regions().values() for zone in zones]
    assert len(names) == len(set(names)) > 400
    for name in names:
        assert Schedule(Frequency.DAILY, name)


def test_every_name_that_a_browser_may_use_is_known():
    """Some still say "Asia/Calcutta", or "Europe/Kyiv" where others say "Europe/Kiev"."""
    for old, new in [
        ("Asia/Calcutta", "Asia/Kolkata"),
        ("Europe/Kiev", "Europe/Kyiv"),
        ("America/Buenos_Aires", "America/Argentina/Buenos_Aires"),
        ("Asia/Saigon", "Asia/Ho_Chi_Minh"),
        ("US/Pacific", "America/Los_Angeles"),
        ("Etc/UTC", "UTC"),
    ]:
        assert find_zone(old) == find_zone(new)
        assert find_zone(new).name == new
    # Everything else is an offset without a place, or older than most readers.
    unknown = {name for name in available_timezones() if find_zone(name) is None}
    assert all("/" not in name or name.startswith("Etc/") for name in unknown), unknown
    assert find_zone("Mars/Olympus") is None
    assert find_zone("") is None


def test_an_old_name_means_the_same_time():
    summer = datetime(2027, 7, 1, tzinfo=UTC)
    for zones in regions().values():
        for zone in zones:
            for old in zone.old_names:
                for moment in (NOW, summer):
                    expected = moment.astimezone(ZoneInfo(zone.name)).utcoffset()
                    assert moment.astimezone(ZoneInfo(old)).utcoffset() == expected, old


def test_cities_have_the_names_people_know():
    assert city_of("Asia/Karachi") == "Karachi"
    assert city_of("America/New_York") == "New York"
    assert city_of("America/Argentina/Buenos_Aires") == "Buenos Aires, Argentina"
    labels = [label for _, zones in choices(NOW) for _, label in zones]
    assert {"Karachi (UTC+5)", "Kolkata (UTC+5:30)", "St Johns (UTC-3:30)", "UTC (UTC)"} <= {
        *labels
    }


def test_the_offset_follows_the_season():
    assert offset("Europe/Paris", NOW) == "UTC+1"
    assert offset("Europe/Paris", datetime(2027, 7, 1, tzinfo=UTC)) == "UTC+2"
    assert offset("Europe/London", NOW) == "UTC"


# ── Forms ───────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "email",
    [
        "sam@example.com",
        "Sam.Vimes+news@Example.co.uk",
        "o'brien@example.org",
        "s@a.io",
        "sam@xn--mnchen-3ya.de",
        "a" * 64 + "@example.com",
    ],
)
def test_real_addresses_are_accepted(email):
    assert SignupForm(email=f" {email} ").address == email.lower()


@pytest.mark.parametrize(
    "email",
    [
        "",
        "sam",
        "sam@",
        "@example.com",
        "sam@example",
        "sam@example.c",
        "sam@example.com, eve@example.com",
        "sam@example.com\nBcc: eve@example.com",
        "sam vimes@example.com",
        "Sam <sam@example.com>",
        "sam..vimes@example.com",
        ".sam@example.com",
        "sam@-example.com",
        "sam@example..com",
        "sam@127.0.0.1",
        '"><script>"@example.com',
        "a" * 250 + "@example.com",
    ],
)
def test_other_addresses_are_not(email):
    assert SignupForm(email=email).address is None


def test_odd_answers_never_reach_the_schedule():
    paris = {"timezone": "Europe/Paris"}
    assert ScheduleForm(**paris, weekly_day="9").schedule().weekly_day == 6
    assert ScheduleForm(**paris, weekly_day="-1").schedule().weekly_day == 6
    assert ScheduleForm(**paris, frequency="hourly").schedule() is None
    assert ScheduleForm(timezone="../../etc/passwd").schedule() is None
    assert ScheduleForm(timezone="Asia/Calcutta").schedule().timezone == "Asia/Kolkata"


# ── What Lumin understood, on its way through the page ──────────────────────


def test_a_reading_comes_back_as_it_was():
    profile = Profile(wants="robots", avoids="Meta", wishes=("robots",), prefers_technical=True)
    reading = Reading(profile, matches=(Match(7, "You asked for robots"),))
    sealed = seal(reading, b"secret")
    assert unseal(sealed, b"secret", "robots", "Meta") == reading
    assert unseal(sealed, b"another secret", "robots", "Meta") is None
    assert unseal(sealed, b"secret", "robots", "") is None  # these are other words
    assert unseal("", b"secret", "robots", "Meta") is None
    assert unseal("not base64!", b"secret", "robots", "Meta") is None


def test_suggestions_are_understood_without_ai():
    profile = without_ai("robotics\n\nAI for coding ", "Business and funding\r\nWork and jobs")
    assert profile.topics == ("coding", "robotics")
    assert profile.blocked_topics == ("work",)
    assert profile.blocked_news_types == ("business",)
    assert without_ai("", "") == Profile()
    assert without_ai("Robotics\nand funny cats", "") is None
    assert without_ai("Robotics", "everything by Meta") is None
    # What is both wanted and avoided is avoided.
    assert without_ai("Robotics", "Robotics").topics == ()


# ── Limits ──────────────────────────────────────────────────────────────────


def test_a_limit_counts_an_hour_and_a_day(session):
    (an_hour, _), (a_day, _) = LIMITS["preview"]
    assert [allow(session, "preview", "sam", NOW) for _ in range(an_hour + 1)] == [
        *[True] * an_hour,
        False,
    ]
    assert allow(session, "preview", "zoe", NOW)
    assert allow(session, "signup", "sam", NOW)
    later = NOW + HOUR + timedelta(minutes=1)
    allowed = [allow(session, "preview", "sam", later) for _ in range(3)]
    assert allowed == [True, False, False]
    assert a_day == an_hour + 1
    assert allow(session, "preview", "sam", later + DAY)


def test_a_refusal_does_not_count(session):
    """Otherwise someone who keeps trying would never get another chance."""
    for _ in range(20):
        allow(session, "letter", "sam", NOW)
    assert session.scalar(select(func.count()).select_from(Attempt)) == 3


def test_one_person_cannot_pretend_to_be_many():
    assert same_visitor("2001:db8:1:2::1") == same_visitor("2001:db8:1:2:ffff::9")
    assert same_visitor("2001:db8:1:2::1") != same_visitor("2001:db8:1:3::1")
    assert same_visitor("203.0.113.7") != same_visitor("203.0.113.8")
    assert same_visitor("something else") == "something else"


def test_scrambled_addresses_reveal_nothing():
    scrambled = scramble(b"secret", "sam@x.test")
    assert "sam" not in scrambled
    assert scrambled == scramble(b"secret", "sam@x.test")
    assert scrambled != scramble(b"another", "sam@x.test")
    assert len(scrambled) == 64  # which is what the column holds


def used(session, purpose, calls=1, tokens=0, when=NOW):
    use = {"purpose": purpose, "requests": calls, "input_tokens": tokens, "occurred_at": when}
    session.add(Usage(provider="groq", **use))
    session.flush()


def test_the_website_has_its_own_part_of_the_ai(session):
    used(session, "preview", calls=WEBSITE_CALLS - 2)
    assert ai_is_free(session, NOW)
    used(session, "profile")
    assert not ai_is_free(session, NOW)
    assert ai_is_free(session, NOW + DAY)
    used(session, "preview", tokens=WEBSITE_TOKENS, when=NOW + DAY)
    assert not ai_is_free(session, NOW + DAY)


def test_readers_come_before_visitors(session):
    """Every reader's next issue keeps its share of what is left."""
    used(session, "triage", tokens=AI_TOKENS - TOKENS_PER_PREVIEW - 2 * TOKENS_PER_ISSUE)
    for number in range(3):
        assert ai_is_free(session, NOW)
        add_reader(session, f"{number}@x.test", "", DAILY, Profile(), NOW)
    assert not ai_is_free(session, NOW)


def test_issues_that_were_made_today_are_not_counted_twice(session):
    used(session, "triage", tokens=AI_TOKENS - TOKENS_PER_PREVIEW - TOKENS_PER_ISSUE)
    add_reader(session, "sam@x.test", "", DAILY, Profile(), NOW)
    used(session, "matching", tokens=4_000)
    assert ai_is_free(session, NOW)


# ── The bot check ───────────────────────────────────────────────────────────


class Cloudflare:
    """Gives these answers, one after the other."""

    def __init__(self, *answers):
        self.answers, self.questions = list(answers), []

    def judge(self, token):
        client = httpx.Client(transport=httpx.MockTransport(self._answer))
        return BotCheck("site key", "secret key", client).judge(token, "203.0.113.7")

    def _answer(self, request):
        fields = parse_qs(request.content.decode())
        self.questions.append({name: values[0] for name, values in fields.items()})
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(
            200, content=answer if isinstance(answer, str) else json.dumps(answer)
        )


def refusal(*codes):
    return {"success": False, "error-codes": list(codes)}


@pytest.mark.parametrize(
    ("answer", "verdict"),
    [
        ({"success": True}, Verdict.PERSON),
        (refusal("timeout-or-duplicate"), Verdict.USED),
        (refusal("invalid-input-response"), Verdict.REFUSED),
        (refusal("invalid-input-secret"), Verdict.REFUSED),
        ({}, Verdict.REFUSED),
    ],
)
def test_what_cloudflare_says_counts(answer, verdict):
    cloudflare = Cloudflare(answer)
    assert cloudflare.judge("a token") is verdict
    [question] = cloudflare.questions
    assert question.pop("idempotency_key")
    assert question == {
        "secret": "secret key",
        "response": "a token",
        "remoteip": "203.0.113.7",
    }


@pytest.mark.parametrize(
    "problem", [httpx.ConnectTimeout("slow"), "<html>Bad gateway", refusal("internal-error")]
)
def test_cloudflare_gets_a_second_chance(problem):
    cloudflare = Cloudflare(problem, {"success": True})
    assert cloudflare.judge("a token") is Verdict.PERSON
    first, second = cloudflare.questions
    assert first == second  # the same key, or the token would count as used
    assert Cloudflare(problem, problem).judge("a token") is Verdict.UNKNOWN


def test_a_missing_token_is_refused_at_once():
    for token in ("", "x" * 3000):
        cloudflare = Cloudflare()
        assert cloudflare.judge(token) is Verdict.REFUSED
        assert cloudflare.questions == []


# ── Finding stories by their words ──────────────────────────────────────────


def story(number, headline, importance=30, **changes) -> Candidate:
    return Candidate(
        id=number,
        headline=headline,
        url="https://news.test",
        importance=importance,
        ready_at=NOW,
        embedding=np.zeros(384),
        **changes,
    )


def test_shared_words_and_topics_find_the_right_stories():
    stories = [story(number, f"Something else {number}", 31) for number in range(40)]
    stories += [
        story(100, "A robotic hand folds shirts"),
        story(101, "Coders like the new assistant"),
        story(102, "Untitled", topics=("chips",)),
        story(103, "Shares fall", companies=("Nvidia",)),
    ]
    profile = Profile(wishes=("robots", "AI for coding", "what Nvidia does"), topics=("chips",))
    found = {candidate.id for candidate in closest(stories, profile, limit=ALWAYS + 4)}
    assert found >= {100, 101, 102, 103}


def test_the_most_important_stories_are_always_among_them():
    stories = [story(number, "A robot", importance=10) for number in range(40)]
    stories += [story(99, "Something huge", importance=95)]
    found = closest(stories, Profile(wishes=("robots",)))
    assert found[0].id == 99
    assert len(found) == LIMIT
    assert closest([], Profile()) == []


# ── Putting it online ───────────────────────────────────────────────────────


SETTINGS = {
    "DATABASE_URL": "postgresql://user:pw@host/db",
    "GROQ_API_KEY": "groq",
    "RESEND_API_KEY": "resend",
    "TURNSTILE_SITE_KEY": "site",
    "TURNSTILE_SECRET_KEY": "secret",
    "BASE_URL": "https://example.com/",
}


@pytest.fixture
def services(monkeypatch):
    """The real services, for these settings. They come before anything in a .env file."""

    def build(**changes):
        for name, value in (SETTINGS | changes).items():
            monkeypatch.setenv(name, value)
        get_settings.cache_clear()
        get_services.cache_clear()
        return get_services()

    yield build
    get_settings.cache_clear()
    get_services.cache_clear()


def test_with_all_keys_the_website_is_open(services):
    site = services()
    assert site.is_open
    assert site.url == "https://example.com"  # links add their own slash
    assert site.bots.site_key == "site"
    assert site.new_llm().calls_left == 3


@pytest.mark.parametrize("key", ["RESEND_API_KEY", "TURNSTILE_SITE_KEY", "TURNSTILE_SECRET_KEY"])
def test_without_email_or_the_bot_check_nobody_can_sign_up(services, key):
    assert not services(**{key: ""}).is_open


def test_without_the_ai_people_can_still_sign_up(services):
    site = services(GROQ_API_KEY="")
    assert site.is_open
    assert site.new_llm is None


def test_what_the_website_signs_depends_on_a_secret(services):
    before = services().secret
    assert services().secret == before  # the same on every one of Vercel's computers
    assert services(DATABASE_URL="postgresql://user:new@host/db").secret != before


def test_vercel_settings_name_files_that_exist():
    settings = json.loads((ROOT / "vercel.json").read_text(encoding="utf-8"))
    [(entry, options)] = settings["functions"].items()
    assert (ROOT / entry).is_file()
    project = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert f'entrypoint = "{entry.removesuffix(".py").replace("/", ".")}:app"' in project
    left_out = options["excludeFiles"].strip("{}").split(",")
    assert all((ROOT / folder.removesuffix("/**")).is_dir() for folder in left_out)
    assert settings["git"]["deploymentEnabled"] == {"main": True, "**": False}
