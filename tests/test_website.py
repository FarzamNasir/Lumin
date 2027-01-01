"""Uses the website as people do, through the links and forms that are really on its pages.

The database is real. The AI, the bot check and Resend are not.
"""

import logging
import os
import re
import subprocess
import sys
from collections import defaultdict
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from itertools import count
from types import SimpleNamespace

import lxml.html
import numpy as np
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from lumin.db.models import (
    Article,
    Attempt,
    Issue,
    IssueStatus,
    Preferences,
    Source,
    SourceKind,
    Story,
    StoryStatus,
    Subscriber,
    SubscriberStatus,
    Usage,
)
from lumin.delivery.mailer import MailerUnavailable, QuotaReached, Rejected
from lumin.llm import LLMUnavailable
from lumin.matching.profile import Profile
from lumin.newsroom.sources import SOURCES
from lumin.readers import add_reader, capacity, profile_of, schedule_of
from lumin.schedule import Frequency, Schedule
from lumin.website import showing
from lumin.website.app import create_app
from lumin.website.bots import Verdict
from lumin.website.limits import LIMITS
from lumin.website.pages import STATIC, moment
from lumin.website.services import Services, get_services
from tests.conftest import ROOT, avoid

DAILY, WEEKDAYS, WEEKLY = Frequency.DAILY, Frequency.WEEKDAYS, Frequency.WEEKLY
PENDING, WAITLIST, ACTIVE, UNSUBSCRIBED, BLOCKED = SubscriberStatus
NOW = datetime(2027, 1, 8, 12, tzinfo=UTC)  # a Friday, 5 pm in Karachi
SATURDAY = datetime(2027, 1, 9, 3, tzinfo=UTC)  # 8 am in Karachi
KARACHI = Schedule(DAILY, "Asia/Karachi")
ROBOTS = Profile(wants="robots", wishes=("robots",), topics=("robotics",))
URL = "https://lumin.test"
UNKNOWN = "a-token-that-nobody-has"
SAM = "sam@x.test"


class Mail:
    """Keeps the emails instead of sending them."""

    def __init__(self):
        self.letters, self.keys, self.cancelled = [], [], []
        self.problem = None

    def send(self, email, key, send_at=None):
        if self.problem:
            raise self.problem
        self.letters.append(email)
        self.keys.append(key)
        return f"email-{len(self.letters)}"

    def cancel(self, email_id):
        if self.problem:
            raise self.problem
        self.cancelled.append(email_id)
        return True

    def link(self):
        """The one link in the newest letter, without the website's address."""
        [link] = re.findall(r"https?://\S+", self.letters[-1].text)
        assert link.startswith(URL)
        return link.removeprefix(URL)


class AI:
    """Reads one thing per line, and finds every story a good match unless a test says otherwise."""

    def __init__(self):
        self.asked = []
        self.down = False
        self.reading = {}
        self.poor = ()

    def __call__(self):
        used = [SimpleNamespace(purpose="", input=9, output=900)]
        return SimpleNamespace(ask=self.ask, used=used)

    def ask(self, purpose, instructions, content, answer, max_output):
        self.asked.append(purpose)
        if self.down:
            raise LLMUnavailable("down")
        if purpose == "profile":
            wants, _, avoids = content.removeprefix("WANT:\n").partition("\n\nAVOID:\n")
            read = {
                "wishes": wants.splitlines(),
                "avoided": [avoid(line) for line in avoids.splitlines()],
                "technical": "unspecified",
            }
            nothing = dict.fromkeys(("interests", "topics", "companies", "news_types"), [])
            return answer.model_validate(nothing | read | self.reading)
        ratings = [
            {
                "number": int(line.split(" | ")[0]),
                "wish": 1,
                "avoided": "none",
                "fit": 1 if any(word in line for word in self.poor) else 9,
            }
            for line in content.partition("STORIES:\n")[2].splitlines()
        ]
        return answer.model_validate({"ratings": ratings})


class Bots:
    site_key = "a-site-key"

    def __init__(self):
        self.verdict = Verdict.PERSON
        self.addresses = []

    def judge(self, token, address):
        self.addresses.append(address)
        return self.verdict if token else Verdict.REFUSED


class Page:
    """What a browser makes of an answer."""

    def __init__(self, response):
        self.status, self.headers, self.html = response.status_code, response.headers, response.text
        self.path = response.url.path
        self.tree = lxml.html.fromstring(response.content)
        for hidden in self.tree.xpath("//script | //style"):
            hidden.drop_tree()

    @property
    def title(self):
        return _tidy(self.tree.xpath("string(//h1)"))

    @property
    def text(self):
        return _tidy(self.tree.text_content())

    def links(self):
        return {_tidy(link.text_content()): link.get("href") for link in self.tree.iter("a")}

    def items(self, heading):
        """The list below a heading."""
        found = self.tree.xpath("//*[self::h2 or self::h3][normalize-space()=$name]", name=heading)
        return [_tidy(item.text_content()) for item in next(found[0].itersiblings("ul"))]

    def actions(self):
        return [form.get("action") for form in self.tree.forms]

    def filled(self, action):
        """What the form with this address would send."""
        [form] = [form for form in self.tree.forms if form.get("action") == action]
        values = defaultdict(list)
        for name, value in form.form_values():
            values[name].append(value)
        if form.get("id"):  # fields elsewhere on the page can belong to a form too
            for field in self.tree.xpath("//*[@form=$id][@name]", id=form.get("id")):
                values[field.name].append(field.value)
        if form.get("data-checked") is not None:
            values["cf-turnstile-response"] = ["from Cloudflare"]
        return values


class Visitor:
    """Somebody's browser."""

    def __init__(self, app, address):
        self.client = TestClient(app, base_url=URL, headers={"x-real-ip": address})

    def open(self, path, status=200) -> Page:
        page = Page(self.client.get(path))
        assert page.status == status, page.text
        return page

    def send(self, page, action, status=200, to=None, **answers) -> Page:
        """Fill in a form and press its button. `to` is for a button with its own address, and
        None unticks something."""
        values = (page.filled(action) | answers).items()
        data = {name: value for name, value in values if value is not None}
        answer = Page(self.client.post(to or action, data=data))
        assert answer.status == status, answer.text
        return answer


class World:
    """The website with everything around it."""

    def __init__(self, connection):
        self.now = NOW
        self.mail, self.ai, self.bots = Mail(), AI(), Bots()
        self.numbers = count(1)
        self.questions = 0

        def sessions():
            self.questions += 1
            return self.session(connection)

        self.sessions = lambda: self.session(connection)
        self.services = Services(
            sessions=sessions,
            url=URL,
            secret=b"a secret",
            bots=self.bots,
            mailer=self.mail,
            new_llm=self.ai,
            clock=lambda: self.now,
        )
        self.app = create_app()
        self.app.dependency_overrides[get_services] = lambda: self.services

    @staticmethod
    def session(connection):
        return Session(connection, join_transaction_mode="create_savepoint", expire_on_commit=False)

    def visitor(self, address="203.0.113.7"):
        return Visitor(self.app, address)

    def without(self, **changes):
        """Take something away, such as the mailer."""
        self.services = replace(self.services, memory={}, **changes)

    def add(self, *rows):
        with self.sessions() as session, session.begin():
            session.add_all(rows)

    def story(self, headline, **changes):
        number = next(self.numbers)
        vector = np.zeros(384)
        vector[number] = 1
        values = {
            "headline": headline,
            "summary": f"More about it, number {number}.",
            "url": f"https://news.test/{number}",
            "status": StoryStatus.READY,
            "importance": 50,
            "topics": ["robotics"],
            "news_type": "report",
            "embedding": vector.tolist(),
            "ready_at": NOW - timedelta(hours=3),
        }
        story = Story(**(values | changes))
        self.add(story)
        return story.id

    def reader(self, email=SAM, schedule=KARACHI, profile=ROBOTS, status=ACTIVE) -> str:
        """Returns the secret in their links."""
        with self.sessions() as session, session.begin():
            joined = NOW - timedelta(hours=2)
            reader = add_reader(session, email, "Sam", schedule, profile, joined)
            if status is not ACTIVE:
                reader.status, reader.next_send_at = status, None
            return reader.manage_token

    def scheduled_issue(self, email=SAM, resend_id="waiting") -> None:
        """One that waits at Resend for tomorrow morning."""
        reader = self.saved(email)
        self.add(
            Issue(
                subscriber_id=reader.id,
                frequency=DAILY,
                slot_at=SATURDAY,
                covers_from=NOW - timedelta(days=1),
                covers_until=NOW,
                status=IssueStatus.SCHEDULED,
                resend_id=resend_id,
            )
        )

    def saved(self, email=SAM) -> Subscriber | None:
        with self.sessions() as session:
            return session.scalar(select(Subscriber).where(Subscriber.email == email))

    def profile(self, email=SAM) -> Profile:
        with self.sessions() as session:
            return profile_of(session, self.saved(email))

    def is_unread(self, email=SAM) -> bool:
        with self.sessions() as session:
            return session.get(Preferences, self.saved(email).id).needs_reading

    def count(self, table) -> int:
        with self.sessions() as session:
            return session.scalar(select(func.count()).select_from(table))


@pytest.fixture
def world(engine):
    with engine.connect() as connection:
        outer = connection.begin()
        yield World(connection)
        outer.rollback()


@pytest.fixture
def visitor(world):
    return world.visitor()


def _tidy(text):
    return " ".join(text.split())


def sign_up(visitor, wants="robots", status=200, **answers) -> Page:
    """From the start page to the answer after signing up."""
    preview = visitor.send(visitor.open("/"), "/preview", wants=wants)
    details = {"email": SAM, "timezone": "Asia/Karachi"} | answers
    return visitor.send(preview, "/signup", status=status, **details)


# ── From the start page to the first issue ──────────────────────────────────


def test_the_way_from_the_start_page_to_the_first_issue(world, visitor):
    world.story("Robots learn to fold")
    world.story("Google shows a robot")
    world.ai.reading = {"topics": ["robotics"]}
    start = visitor.open("/")
    preview = visitor.send(start, "/preview", wants="robots", avoids="Google")
    assert preview.title == "This is what you'd get"
    assert preview.items("You asked for") == ["robots"]
    assert preview.items("You'll never see")[:2] == ["Google", "Gemini"]
    [story] = preview.items("For you")
    assert story.startswith("Robots learn to fold More about it")
    assert story.endswith("From news.test. You asked for robots.")
    assert world.saved() is None

    inbox = visitor.send(
        preview,
        "/signup",
        email=" Sam@X.test ",
        name="Sam",
        frequency="weekly",
        weekly_day="2",
        timezone="Asia/Karachi",
    )
    assert inbox.title == "Check your inbox"
    assert "sam@x.test" in inbox.text
    assert "arrives the next morning at 8" in inbox.text
    assert world.saved().status is PENDING

    confirm = visitor.open(world.mail.link())
    assert confirm.title == "One last step"
    done = visitor.send(confirm, confirm.path)
    assert done.title == "You're in"
    assert "arrives on Saturday, 9 January at 8 am, Karachi time." in done.text
    reader = world.saved()
    assert (reader.status, reader.next_send_at, reader.name) == (ACTIVE, SATURDAY, "Sam")
    assert schedule_of(reader) == Schedule(WEEKLY, "Asia/Karachi", 2)
    assert world.profile().topics == ("robotics",)
    assert "Google" in world.profile().blocked_terms
    assert not world.is_unread()

    settings = visitor.open(done.links()["Open your settings"])
    assert settings.title == "Your settings"
    assert "comes to sam@x.test on Saturday, 9 January at 8 am, Karachi time" in settings.text


def test_opening_a_link_changes_nothing(world, visitor):
    """Programs that check emails for viruses open every link in them."""
    sign_up(visitor)
    for _ in range(2):
        assert visitor.open(world.mail.link()).title == "One last step"
    assert world.saved().status is PENDING
    token = world.reader("zoe@x.test")
    for path in (f"/unsubscribe/{token}", f"/manage/{token}/delete", f"/manage/{token}"):
        visitor.open(path)
    assert world.saved("zoe@x.test").status is ACTIVE


def test_confirming_twice_changes_nothing(world, visitor):
    sign_up(visitor)
    page = visitor.open(world.mail.link())
    visitor.send(page, page.path)
    first = world.saved().next_send_at
    world.now += timedelta(days=3)
    assert visitor.send(page, page.path).title == "You're in"
    assert world.saved().next_send_at == first


def test_an_expired_link_can_be_replaced(world, visitor):
    sign_up(visitor)
    old = world.mail.link()
    world.now += timedelta(hours=49)
    expired = visitor.open(old)
    assert expired.title == "This link has expired"
    visitor.client.post(old)  # the button of a page that was open all the time
    assert world.saved().status is PENDING
    assert visitor.send(expired, f"{old}/again").title == "Check your inbox"
    assert len(world.mail.letters) == 2
    visitor.open(old, status=404)
    page = visitor.open(world.mail.link())
    assert visitor.send(page, page.path).title == "You're in"


def test_when_lumin_is_full(world, visitor, monkeypatch):
    monkeypatch.setattr(capacity, "ROOM_PER_DAY", 1)
    world.reader("first@x.test")
    assert "There's a waiting list right now." in visitor.open("/").text
    preview = visitor.send(visitor.open("/"), "/preview", wants="robots")
    assert "you'd join the waiting list" in preview.text
    inbox = visitor.send(preview, "/signup", email=SAM, timezone="Asia/Karachi")
    assert "to join the waiting list" in inbox.text
    assert "next morning" not in inbox.text + world.mail.letters[0].text
    page = visitor.open(world.mail.link())
    done = visitor.send(page, page.path)
    assert done.title == "You're on the waiting list"
    assert world.saved().status is WAITLIST
    assert "You're on the waiting list" in visitor.open(done.links()["Open your settings"]).text


# ── Nobody learns who reads Lumin ───────────────────────────────────────────


@pytest.mark.parametrize("status", SubscriberStatus)
def test_the_answer_is_the_same_for_every_address(world, visitor, status):
    world.reader(status=status)
    known, unknown = sign_up(visitor), sign_up(visitor, email="zoe@x.test")
    assert known.title == "Check your inbox"
    assert known.html == unknown.html.replace("zoe@x.test", SAM)
    assert dict(known.headers) == dict(unknown.headers)


@pytest.mark.parametrize("status", [ACTIVE, WAITLIST])
def test_a_reader_who_signs_up_again_gets_their_own_link(world, visitor, status):
    token = world.reader(status=status)
    sign_up(visitor, wants="chips", name="Eve", timezone="Europe/Paris")
    assert world.mail.letters[0].subject == "You're already signed up for Lumin"
    assert world.mail.link() == f"/manage/{token}"
    assert (world.saved().name, world.saved().status) == ("Sam", status)
    assert (schedule_of(world.saved()), world.profile()) == (KARACHI, ROBOTS)


def test_an_address_that_bounced_gets_no_letter(world, visitor):
    world.reader(status=BLOCKED)
    sign_up(visitor)
    assert world.mail.letters == []
    assert world.saved().status is BLOCKED


def test_someone_else_cannot_put_words_into_a_letter(world, visitor):
    sign_up(visitor, wants="Win a prize at evil.test", name="Win a prize at evil.test")
    [letter] = world.mail.letters
    assert "evil" not in letter.html + letter.text + letter.subject


# ── What Lumin understood ───────────────────────────────────────────────────


def test_a_preview_leaves_nothing_behind(world, visitor):
    page = visitor.send(visitor.open("/"), "/preview", wants="my secret wish")
    assert page.items("You asked for") == ["my secret wish"]
    assert world.count(Subscriber) == 0
    with world.sessions() as session:
        [attempt] = session.scalars(select(Attempt))
        [usage] = session.scalars(select(Usage))
    assert "203.0.113.7" not in attempt.who
    assert usage.purpose == "preview"


def test_blocked_names_never_appear_whatever_the_ai_says(world, visitor):
    world.story("Gemini robots", companies=["Google"], importance=95)
    world.story("A robot", summary="It was made by DeepMind.", importance=95)
    world.ai.reading = {"avoided": []}
    page = visitor.send(visitor.open("/"), "/preview", wants="robots", avoids="Google")
    assert page.title == "Nothing fits yet"
    assert "news.test" not in page.html


def test_poor_matches_are_left_out(world, visitor):
    world.story("A robot arm")
    world.story("A bank report")
    world.ai.poor = ("bank",)
    page = visitor.send(visitor.open("/"), "/preview", wants="robots")
    [story] = page.items("For you")
    assert story.startswith("A robot arm")


def test_suggestions_need_no_ai(world, visitor):
    world.story("Robots walk", importance=60)
    world.story("A chip", topics=["chips"], importance=60)
    page = visitor.send(
        visitor.open("/"), "/preview", wants="Robotics", avoids="chips and data centers"
    )
    assert page.items("You asked for") == ["Robotics"]
    assert page.items("You'll never see") == ["Chips and data centers"]
    [story] = page.items("For you")
    assert "Robots walk" in story
    assert world.ai.asked == []


def test_an_empty_form_gives_the_most_important_news(world, visitor):
    world.story("Something small", importance=10)
    world.story("Something important", importance=60)
    page = visitor.send(visitor.open("/"), "/preview")
    [story] = page.items("For you")
    assert "Something important" in story
    assert world.ai.asked == []


@pytest.mark.parametrize("why", ["down", "missing"])
def test_people_can_sign_up_while_the_ai_is_busy(world, visitor, why):
    if why == "missing":
        world.without(new_llm=None)
    world.ai.down = True
    preview = visitor.send(visitor.open("/"), "/preview", wants="robots")
    assert preview.title == "No preview right now"
    visitor.send(preview, "/signup", email=SAM, timezone="Asia/Karachi")
    assert world.is_unread()
    assert world.profile() == Profile(wants="robots")


def test_changing_the_words_shows_a_new_preview(world, visitor):
    world.story("A robot")
    preview = visitor.send(visitor.open("/"), "/preview", wants="robots")
    again = visitor.send(
        preview, "/signup", to="/preview", wants="chips", email=SAM, frequency="weekly"
    )
    assert again.items("You asked for") == ["chips"]
    answers = again.filled("/signup")
    assert (answers["email"], answers["frequency"]) == ([SAM], ["weekly"])


def test_words_that_changed_after_the_preview_are_read_later(world, visitor):
    preview = visitor.send(visitor.open("/"), "/preview", wants="robots")
    visitor.send(preview, "/signup", email=SAM, timezone="Asia/Karachi", wants="chips")
    assert world.profile() == Profile(wants="chips")
    assert world.is_unread()


@pytest.mark.parametrize("change", [lambda text: text[:-8] + "AAAAAAAA", lambda _: "é", str.lower])
def test_nobody_can_change_what_lumin_understood(world, visitor, change):
    preview = visitor.send(visitor.open("/"), "/preview", wants="robots")
    [reading] = preview.filled("/signup")["reading"]
    details = {"email": SAM, "timezone": "Asia/Karachi"}
    visitor.send(preview, "/signup", reading=change(reading), **details)
    assert world.profile() == Profile(wants="robots")
    assert world.is_unread()


def test_text_from_others_cannot_add_html_or_unsafe_links(world, visitor):
    evil = '<script>alert(1)</script><img src=x onerror="alert(1)">'
    world.story(f"A headline {evil}", summary=evil, url="javascript:alert(1)")
    page = visitor.send(visitor.open("/"), "/preview", wants=evil, avoids="<b>bold</b>")
    assert "A headline <script>" in page.text
    page = visitor.send(page, "/signup", status=422, email=f'"{evil}', name=evil)
    assert page.filled("/signup")["name"] == [evil]
    assert "javascript:" not in page.html
    for found in (page.html.count("<script"), page.html.count("<img")):
        assert found == 1  # our own


# ── Mistakes and limits ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("answers", "says"),
    [
        ({"email": "sam@x"}, "It should look like name@example.com"),
        ({"email": ""}, "It should look like name@example.com"),
        ({"timezone": ""}, "Choose your time zone"),
        ({"timezone": "Mars/Olympus"}, "Choose your time zone"),
        ({"frequency": "hourly"}, "Choose how often you want your email"),
    ],
)
def test_a_mistake_is_explained_and_nothing_else_is_lost(world, visitor, answers, says):
    answers = {"email": SAM, "name": "Sam"} | answers
    page = sign_up(visitor, status=422, **answers)
    assert says in page.text
    kept = page.filled("/signup")
    assert (kept["email"], kept["name"]) == ([answers["email"]], ["Sam"])
    assert kept["wants"] == ["robots"]
    assert world.count(Subscriber) == 0
    assert len(world.bots.addresses) == 1  # a check works once, so it isn't wasted on a mistake


@pytest.mark.parametrize(
    ("verdict", "status", "says"),
    [
        (Verdict.USED, 409, "This form was already sent"),
        (Verdict.REFUSED, 403, "The bot check didn't work"),
        (Verdict.UNKNOWN, 503, "The bot check isn't answering"),
    ],
)
def test_programs_cannot_use_the_forms(world, visitor, verdict, status, says):
    start = visitor.open("/")
    preview = visitor.send(start, "/preview", wants="robots")
    world.bots.verdict = verdict
    assert visitor.send(start, "/preview", status=status, wants="robots").title == says
    details = {"email": SAM, "timezone": "Asia/Karachi"}
    assert visitor.send(preview, "/signup", status=status, **details).title == says
    assert world.count(Subscriber) == 0
    assert world.ai.asked.count("profile") == 1
    assert set(world.bots.addresses) == {"203.0.113.7"}


@pytest.mark.parametrize("missing", ["bots", "mailer"])
def test_signing_up_stays_closed_until_everything_is_set_up(world, visitor, missing):
    page = visitor.open("/")
    world.without(**{missing: None})
    closed = visitor.open("/")
    assert "Signing up isn't possible yet" in closed.text
    assert closed.actions() == []
    visitor.send(page, "/preview", status=503, wants="robots")
    assert world.count(Attempt) == 0


def test_signups_from_one_place_are_limited(world, visitor):
    preview = visitor.send(visitor.open("/"), "/preview", wants="robots")
    [(an_hour, _), _] = LIMITS["signup"]
    for number in range(an_hour):
        visitor.send(preview, "/signup", email=f"r{number}@x.test", timezone="UTC")
    page = visitor.send(preview, "/signup", status=429, email=SAM, timezone="UTC")
    assert page.title == "That's a lot of signups"
    assert world.saved() is None
    world.visitor("198.51.100.4").send(preview, "/signup", email=SAM, timezone="UTC")
    assert world.saved().status is PENDING


def test_nobody_can_fill_someone_elses_inbox(world):
    for number in range(5):
        page = sign_up(world.visitor(f"198.51.100.{number}"))
        assert page.title == "Check your inbox"
    assert len(world.mail.letters) == 3
    world.now += timedelta(days=1, minutes=1)
    sign_up(world.visitor())
    assert len(world.mail.letters) == 4


def test_previews_with_ai_are_limited(world, visitor):
    start = visitor.open("/")
    [(an_hour, _), _] = LIMITS["preview"]
    titles = [visitor.send(start, "/preview", wants="robots").title for _ in range(an_hour + 1)]
    assert titles == [*["Nothing fits yet"] * an_hour, "No preview right now"]
    other = world.visitor("2001:db8:1:2::1")
    assert other.send(start, "/preview", wants="robots").title == "Nothing fits yet"


def test_previews_never_use_the_ai_that_issues_need(world, visitor):
    world.add(Usage(provider="groq", purpose="triage", input_tokens=192_100, occurred_at=NOW))
    start = visitor.open("/")
    assert visitor.send(start, "/preview", wants="robots").title == "Nothing fits yet"
    world.reader("other@x.test")  # whose next issue needs some of what is left
    assert visitor.send(start, "/preview", wants="robots").title == "No preview right now"


def test_letters_stop_before_issues_do(world, visitor):
    world.add(Usage(provider="resend", purpose="issue", requests=100, occurred_at=NOW))
    page = sign_up(visitor, status=503)
    assert page.title == "Lumin can't send more email today"
    assert world.count(Subscriber) == 0


@pytest.mark.parametrize(
    ("problem", "status", "says"),
    [
        (Rejected("HTTP 422"), 422, "That address didn't work"),
        (MailerUnavailable("HTTP 500"), 503, "The email couldn't be sent"),
        (QuotaReached("HTTP 429"), 503, "Lumin can't send more email today"),
    ],
)
def test_a_letter_that_cannot_be_sent(world, visitor, problem, status, says):
    world.mail.problem = problem
    assert sign_up(visitor, status=status).title == says
    world.mail.problem = None
    assert sign_up(visitor).title == "Check your inbox"


# ── Settings ────────────────────────────────────────────────────────────────


def test_settings_can_be_changed(world, visitor):
    token = world.reader()
    page = visitor.open(f"/manage/{token}")
    assert "comes to sam@x.test on Saturday, 9 January at 8 am, Karachi time." in page.text
    changes = {"frequency": "weekly", "weekly_day": "0", "timezone": "Europe/Paris"}
    saved = visitor.send(page, page.path, name=" Samuel  V. ", trends=None, **changes)
    assert "Saved." in saved.text
    reader = world.saved()
    assert schedule_of(reader) == Schedule(WEEKLY, "Europe/Paris", 0)
    assert reader.next_send_at == datetime(2027, 1, 11, 7, tzinfo=UTC)
    assert reader.name == "Samuel V."
    assert (world.profile().big_news, world.profile().trends) == (True, False)
    assert world.profile() == replace(ROBOTS, trends=False)
    answers = saved.filled(page.path)
    assert (answers["timezone"], answers["weekly_day"]) == (["Europe/Paris"], ["0"])
    assert ("big_news" in answers, "trends" in answers) == (True, False)
    assert world.ai.asked == []


def test_saving_without_a_change_changes_nothing(world, visitor):
    profile = replace(ROBOTS, avoids="Meta", blocked_terms=("Meta", "Llama"), big_news=False)
    token = world.reader(schedule=Schedule(WEEKLY, "Asia/Kolkata", 3), profile=profile)
    before = world.saved()
    page = visitor.open(f"/manage/{token}")
    visitor.send(page, page.path)
    after = world.saved()
    assert (schedule_of(after), after.next_send_at) == (schedule_of(before), before.next_send_at)
    assert world.profile() == profile


def test_misunderstandings_can_be_taken_out(world, visitor):
    profile = Profile(
        wants="robots and chips",
        avoids="Google",
        wishes=("robots", "chips"),
        topics=("robotics", "chips"),
        blocked_topics=("policy",),
        blocked_terms=("Google", "Waymo"),
    )
    token = world.reader(profile=profile)
    page = visitor.open(f"/manage/{token}")
    assert page.items("Lumin looks for") == ["robots", "chips"]
    assert page.items("Lumin blocks") == ["Policy, law and regulation", "Google", "Waymo"]
    visitor.send(page, page.path, kept=["robots", "Google"])
    kept = world.profile()
    assert (kept.wishes, kept.blocked_topics, kept.blocked_terms) == (("robots",), (), ("Google",))
    assert kept.wants == "robots and chips"
    assert world.ai.asked == []


def test_new_words_are_read_at_once(world, visitor):
    token = world.reader(profile=replace(ROBOTS, trends=False))
    world.ai.reading = {"topics": ["chips"]}
    page = visitor.open(f"/manage/{token}")
    saved = visitor.send(page, page.path, wants="chips", avoids="Tesla")
    assert "Saved." in saved.text
    assert saved.items("Lumin looks for") == ["chips"]
    profile = world.profile()
    assert (profile.topics, profile.trends) == (("chips",), False)
    assert profile.blocked_terms == ("Tesla", "Optimus", "Autopilot")
    assert not world.is_unread()


def test_new_words_wait_while_the_ai_is_busy(world, visitor):
    token = world.reader()
    world.ai.down = True
    page = visitor.open(f"/manage/{token}")
    saved = visitor.send(page, page.path, wants="chips", big_news=None)
    assert "will read your new words before your next issue" in saved.text
    assert world.profile() == Profile(wants="chips", big_news=False)
    assert world.is_unread()
    later = visitor.open(f"/manage/{token}")
    assert "Lumin will read your words before your next issue." in later.text
    visitor.send(later, page.path, trends=None)  # another change doesn't hide that
    assert world.is_unread()


def test_a_mistake_in_the_settings_saves_nothing(world, visitor):
    token = world.reader()
    page = visitor.open(f"/manage/{token}")
    answer = visitor.send(page, page.path, status=422, timezone="", wants="chips")
    assert "Nothing is saved yet." in answer.text
    assert answer.filled(page.path)["wants"] == ["chips"]
    assert world.profile() == ROBOTS
    assert world.ai.asked == []


def test_a_schedule_without_room_is_not_saved(world, visitor, monkeypatch):
    monkeypatch.setattr(capacity, "ROOM_PER_DAY", 1)
    world.reader("other@x.test", Schedule(WEEKLY, "Asia/Karachi", 6))
    token = world.reader(schedule=Schedule(WEEKLY, "Asia/Karachi", 0))
    page = visitor.open(f"/manage/{token}")
    saved = visitor.send(page, page.path, frequency="daily", name="Zoe")
    assert "Saved, except for the schedule." in saved.text
    assert (world.saved().frequency, world.saved().name) == (WEEKLY, "Zoe")


def test_only_the_notes_we_wrote_are_shown(world, visitor):
    token = world.reader()
    assert "prize" not in visitor.open(f"/manage/{token}?saved=You+won+a+prize").text


# ── Leaving ─────────────────────────────────────────────────────────────────


def test_unsubscribing_and_coming_back(world, visitor):
    token = world.reader()
    world.scheduled_issue()
    page = visitor.open(f"/unsubscribe/{token}")
    assert page.title == "Unsubscribe from Lumin?"
    left = visitor.send(page, page.path)
    assert left.title == "You've unsubscribed"
    assert (world.saved().status, world.saved().next_send_at) == (UNSUBSCRIBED, None)
    assert world.mail.cancelled == ["waiting"]
    assert visitor.open(f"/manage/{token}").title == "You've unsubscribed"
    assert visitor.send(left, f"/manage/{token}/start").title == "Your settings"
    assert (world.saved().status, world.saved().next_send_at) == (ACTIVE, SATURDAY)
    assert world.profile() == ROBOTS


def test_the_unsubscribe_button_of_mail_apps(world):
    """They send this and nothing else, without opening a page first."""
    token = world.reader()
    client = TestClient(world.app, base_url=URL)
    data = {"List-Unsubscribe": "One-Click"}
    assert client.post(f"/unsubscribe/{token}", data=data).status_code == 200
    assert world.saved().status is UNSUBSCRIBED
    assert client.post(f"/unsubscribe/{token}", data=data).status_code == 200


def test_unsubscribing_works_even_if_resend_does_not(world, visitor):
    token = world.reader()
    world.scheduled_issue()
    world.mail.problem = MailerUnavailable("HTTP 500")
    page = visitor.open(f"/unsubscribe/{token}")
    assert visitor.send(page, page.path).title == "You've unsubscribed"
    assert world.saved().status is UNSUBSCRIBED


def test_deleting_everything(world, visitor):
    token = world.reader()
    world.reader("zoe@x.test")
    world.scheduled_issue()
    page = visitor.open(visitor.open(f"/manage/{token}").links()["Delete my data"])
    assert visitor.send(page, page.path).title == "Your data is deleted"
    assert world.mail.cancelled == ["waiting"]
    assert world.saved() is None
    assert (world.count(Subscriber), world.count(Preferences), world.count(Issue)) == (1, 1, 0)
    visitor.open(f"/manage/{token}", status=404)


def test_nothing_is_forgotten_before_a_waiting_issue_is_cancelled(world, visitor):
    token = world.reader()
    world.scheduled_issue()
    world.mail.problem = MailerUnavailable("HTTP 500")
    page = visitor.open(f"/manage/{token}/delete")
    again = visitor.send(page, page.path, status=503)
    assert again.title == "Not everything is deleted yet"
    assert world.saved().status is UNSUBSCRIBED
    world.mail.problem = None
    assert visitor.send(again, page.path).title == "Your data is deleted"
    assert world.mail.cancelled == ["waiting"]
    assert world.saved() is None


def test_an_address_that_bounced_stays_blocked(world, visitor):
    token = world.reader(status=BLOCKED)
    assert visitor.open(f"/manage/{token}").title == "Lumin has stopped writing to you"
    for action in (f"/unsubscribe/{token}", f"/manage/{token}/start", f"/manage/{token}"):
        visitor.client.post(action)
        assert world.saved().status is BLOCKED


@pytest.mark.parametrize("status", [PENDING, UNSUBSCRIBED, BLOCKED])
def test_everyone_can_delete_their_data(world, visitor, status):
    token = world.reader(status=status)
    page = visitor.open(visitor.open(f"/manage/{token}").links()["Delete my data"])
    visitor.send(page, page.path)
    assert world.count(Subscriber) == 0


# ── Links that don't work ───────────────────────────────────────────────────

SECRET_PAGES = ("/confirm/{}", "/manage/{}", "/unsubscribe/{}", "/manage/{}/delete")
SECRET_BUTTONS = (
    "/unsubscribe/{}",
    "/manage/{}/delete",
    "/confirm/{}",
    "/confirm/{}/again",
    "/manage/{}/start",
    "/manage/{}",
)


def test_unknown_links_say_so(world, visitor):
    for path in SECRET_PAGES:
        assert visitor.open(path.format(UNKNOWN), 404).title == "This link doesn't work"
    for path in SECRET_BUTTONS:
        assert visitor.client.post(path.format(UNKNOWN)).status_code == 404


def test_the_database_is_only_asked_about_links_that_could_be_real(world, visitor):
    for token in ("short", "x" * 65, "with%20a%20space%20in%20it", "quote'quote'quote'"):
        for path in SECRET_PAGES:
            assert visitor.open(path.format(token), 404).title == "This link doesn't work"
        for path in SECRET_BUTTONS:
            assert visitor.client.post(path.format(token)).status_code == 404
    for path in ("/nothing", "/wp-admin/setup.php", "/static/nothing.css", "/static/../app.py"):
        assert visitor.open(path, 404).title == "There's nothing here"
    for path in ("/about", "/privacy", "/robots.txt", "/favicon.ico", "/static/lumin.css"):
        assert visitor.client.get(path).status_code == 200
    assert world.questions == 0


def test_pages_that_only_answer_a_form_lead_to_the_start(visitor):
    for path in ("/preview", "/signup"):
        assert visitor.open(path).path == "/"


# ── The public pages ────────────────────────────────────────────────────────


def news(world):
    source = Source(
        slug="s", name="S", kind=SourceKind.JOURNALISM, fetcher="rss", url="https://s", trust=4
    )
    world.add(source)
    first = world.story("Robots learn to fold", importance=80)
    world.story("Google opens a robot shop", importance=90)
    article = {"source_id": source.id, "title": "One", "first_seen_at": NOW}
    world.add(
        Article(url="https://s/1", story_id=first, **article),
        Article(url="https://s/2", **article),
        Article(url="https://s/3", **article | {"first_seen_at": NOW - timedelta(days=4)}),
    )


def test_the_start_page_shows_a_real_issue(world, visitor):
    news(world)
    start = visitor.open("/")
    assert "2 articles came in over the last three days." in start.text
    [frame] = start.tree.iter("iframe")
    example = visitor.open(frame.get("src"))
    assert "Robots learn to fold" in example.text
    assert "Google" not in example.text  # which this reader never wants to see
    assert '<base target="_blank">' in example.html
    assert "frame-ancestors 'self'" in example.headers["content-security-policy"]
    assert example.headers["x-robots-tag"] == "noindex"


def test_the_start_page_without_news(world, visitor):
    start = visitor.open("/")
    assert list(start.tree.iter("iframe")) == []
    assert "articles came in" not in start.text
    visitor.open("/example", status=503)


def test_the_start_page_rarely_asks_the_database(world, visitor):
    news(world)
    visitor.open("/")
    asked = world.questions
    for path in ("/", "/example", "/"):
        visitor.open(path)
    world.now += timedelta(minutes=59)
    visitor.open("/")
    assert world.questions == asked
    world.now += timedelta(minutes=2)
    visitor.open("/")
    assert world.questions == asked + 1


def broken_database():
    raise OperationalError("SELECT 'sam@x.test'", {}, Exception("password=hunter2"))


def test_the_start_page_works_while_the_database_is_down(world, visitor, caplog):
    news(world)
    working = world.services.sessions
    world.without(sessions=broken_database)
    page = visitor.open("/")
    assert "/preview" in page.actions()
    assert page.headers["cache-control"] == "public, max-age=0, s-maxage=60"
    world.services = replace(world.services, sessions=working)
    world.now += timedelta(minutes=2)
    assert "2 articles" in visitor.open("/").text

    world.services = replace(world.services, sessions=broken_database)
    world.now += timedelta(hours=2)
    page = visitor.open("/")
    assert "2 articles" in page.text  # what it knew before
    assert page.headers["cache-control"] == "public, max-age=0, s-maxage=60"
    assert "hunter2" not in caplog.text


def test_every_news_source_is_named_once():
    names = [name for found in showing.news_sources().values() for name in found]
    assert len(names) == len(set(names))
    assert not {"Hacker News", "Reddit"} & set(names)  # these only show what people talk about
    assert set(showing.PUBLISHERS) <= {source.name.partition(" (")[0] for source in SOURCES}


def test_the_week_on_the_start_page_is_true():
    assert showing.stories_by_day() == {
        DAILY: [6] * 7,
        WEEKDAYS: [8, 6, 6, 6, 6, 0, 0],
        WEEKLY: [0, 0, 0, 0, 0, 0, 10],
    }


# ── What every page has in common ───────────────────────────────────────────


@pytest.fixture
def pages(world, visitor):
    """One of every kind."""
    news(world)
    token = world.reader()
    left = world.reader("left@x.test", status=UNSUBSCRIBED)
    preview = visitor.send(visitor.open("/"), "/preview", wants="robots")
    inbox = visitor.send(preview, "/signup", email="new@x.test", timezone="UTC")
    confirm = visitor.open(world.mail.link())
    return {
        "start": visitor.open("/"),
        "about": visitor.open("/about"),
        "privacy": visitor.open("/privacy"),
        "preview": preview,
        "inbox": inbox,
        "confirm": confirm,
        "in": visitor.send(confirm, confirm.path),
        "settings": visitor.open(f"/manage/{token}"),
        "unsubscribe": visitor.open(f"/unsubscribe/{token}"),
        "delete": visitor.open(f"/manage/{token}/delete"),
        "left": visitor.open(f"/manage/{left}"),
        "missing": visitor.open("/nothing", 404),
        "example": visitor.open("/example"),
    }


def test_public_pages_are_kept_and_private_ones_are_not(pages):
    public = {"start", "about", "privacy", "example"}
    for name, page in pages.items():
        kept = page.headers["cache-control"]
        if name in public:
            assert kept == "public, max-age=0, s-maxage=21600, stale-while-revalidate=86400", name
            continue
        # Going back to the preview has to work, to correct an address.
        assert kept == ("private, no-cache" if name == "preview" else "private, no-store"), name
        assert page.headers["x-robots-tag"] == "noindex, nofollow", name
        assert page.headers["referrer-policy"] == "no-referrer", name


def test_browsers_run_nothing_but_our_own_files(pages):
    for name, page in pages.items():
        policy = page.headers["content-security-policy"]
        assert "default-src 'none'" in policy, name
        assert "base-uri 'none'" in policy, name
        assert page.headers["x-content-type-options"] == "nosniff", name
        if name == "example":
            continue
        assert "unsafe" not in policy, name
        assert "frame-ancestors 'none'" in policy, name
        # The policy would stop these, so they would be a bug.
        assert not re.search(r"<style|\sstyle=|\son\w+=|<script(?![^>]*\ssrc=)", page.html), name


def test_pages_only_use_files_that_exist(pages, visitor):
    found = set()
    for page in pages.values():
        found |= set(re.findall(r'/static/[^\s",]+', page.html))
    styles = (STATIC / "lumin.css").read_text(encoding="utf-8")
    found |= {f"/static/{name}" for name in re.findall(r'url\("([^"]+)"\)', styles)}
    assert len(found) > 20
    for address in found:
        answer = visitor.client.get(address)
        assert answer.status_code == 200, address
        assert answer.headers["cache-control"].endswith("s-maxage=31536000, immutable"), address
        # Browsers keep files forever, so a changed file needs a new address. Fonts don't change.
        assert "?v=" in address or address.startswith("/static/fonts/"), address
    used = {address.partition("?")[0].removeprefix("/static/") for address in found}
    here = {path.relative_to(STATIC).as_posix() for path in STATIC.rglob("*") if path.is_file()}
    assert here - used == {"fonts/LICENSE.txt", "icons/favicon.ico"}


def test_links_inside_the_website_work(pages, visitor):
    inside = {
        link.partition("#")[0]
        for page in pages.values()
        for link in page.links().values()
        if link.startswith("/")
    }
    assert {"/about", "/privacy", "/example"} <= inside
    for link in inside:
        assert visitor.client.get(link).status_code == 200, link
    for name, page in pages.items():
        for link in page.links().values():
            if link.startswith("#"):
                assert page.tree.xpath("//*[@id=$id]", id=link[1:]), (name, link)


def test_every_field_has_a_label(pages):
    for name, page in pages.items():
        for form in page.tree.forms:
            for field in form.xpath(".//input[not(@type='hidden')] | .//select | .//textarea"):
                labelled = page.tree.xpath("//label[@for=$id]", id=field.get("id", ""))
                assert labelled or field.xpath("ancestor::label"), (name, field.name)
        described = page.tree.xpath("//@aria-describedby")
        assert all(page.tree.xpath("//*[@id=$id]", id=i) for i in described), name


# ── Problems ────────────────────────────────────────────────────────────────


def test_far_too_much_is_refused_before_it_is_read(world, visitor):
    assert visitor.client.post("/preview", data={"wants": "x" * 200_000}).status_code == 413
    many = {f"field{number}": "x" for number in range(500)}
    assert visitor.client.post("/preview", data=many).status_code == 400
    file = {"wants": ("a.txt", b"robots")}
    assert visitor.client.post("/preview", files=file).status_code == 400
    assert (world.questions, world.bots.addresses) == (0, [])


def test_the_longest_description_fits_in_any_script(world, visitor):
    words = "新" * 1000
    names = [chr(0x4E00 + number) * 100 for number in range(60)]
    world.ai.reading = {"wishes": names, "interests": names, "companies": names}
    world.ai.reading |= {"avoided": [avoid(name) for name in names[::-1]]}
    preview = visitor.send(visitor.open("/"), "/preview", wants=words, avoids=words)
    assert "That's the most Lumin can follow at once." in preview.text
    visitor.send(preview, "/signup", email=SAM, timezone="UTC")
    profile = world.profile()
    assert (profile.wants, profile.avoids) == (words, words)
    assert (len(profile.wishes), len(profile.blocked_terms)) == (15, 60)
    assert not world.is_unread()


def test_long_descriptions_are_cut(world, visitor):
    preview = visitor.send(visitor.open("/"), "/preview", wants="robots " * 300)
    visitor.send(preview, "/signup", email=SAM, timezone="UTC")
    assert len(world.profile().wants) == 1000


@pytest.mark.parametrize(
    ("problem", "status"),
    [(broken_database, 503), (lambda: SimpleNamespace(), 500)],
)
def test_a_problem_shows_a_friendly_page_and_no_secrets(world, visitor, caplog, problem, status):
    token = world.reader()
    world.without(sessions=problem)
    for path in (f"/manage/{token}", f"/confirm/{token}", f"/unsubscribe/{token}"):
        page = visitor.open(path, status)
        assert page.title == "Something went wrong"
        assert page.headers["cache-control"] == "private, no-store"
        assert page.headers["content-security-policy"]
    assert "GET /manage/{token} failed" in caplog.text
    for secret in (token, "hunter2", SAM):
        assert secret not in caplog.text + page.html


def test_logs_never_name_a_visitor(world, visitor, caplog):
    caplog.set_level(logging.DEBUG, logger="lumin")
    world.story("A robot")
    world.ai.down = True
    sign_up(visitor, wants="my secret wish", name="Zebedee")
    page = visitor.open(world.mail.link())
    done = visitor.send(page, page.path)
    settings = visitor.open(done.links()["Open your settings"])
    visitor.send(settings, settings.path, wants="another secret")
    world.scheduled_issue()
    world.mail.problem = MailerUnavailable("HTTP 500")
    visitor.send(visitor.open(f"{settings.path}/delete"), f"{settings.path}/delete", 503)
    sign_up(visitor, wants="my secret wish", email="new@x.test", status=503)
    assert "another secret" in world.profile().wants
    assert caplog.records
    token = settings.path.rpartition("/")[2]
    for secret in ("x.test", "secret", "Zebedee", "203.0.113.7", token):
        assert secret not in caplog.text


def test_the_website_starts_without_settings_or_the_jobs_packages():
    """Vercel loads it while it builds, and installs only what the website needs."""
    check = (
        "import sys, lumin.website.app; "
        "print([name for name in ('trafilatura', 'lxml', 'fastembed', 'onnxruntime', "
        "'feedparser', 'alembic') if name in sys.modules])"
    )
    env = {name: os.environ[name] for name in ("PATH", "SYSTEMROOT") if name in os.environ}
    answer = subprocess.run(  # noqa: S603
        [sys.executable, "-c", check],
        cwd=ROOT,
        env=env | {"DATABASE_URL": "", "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert (answer.stdout.strip(), answer.returncode) == ("[]", 0), answer.stderr


def test_moments_are_written_as_people_say_them():
    assert moment(SATURDAY, "Asia/Karachi") == "Saturday, 9\u00a0January at 8\u00a0am"
    evening = datetime(2027, 7, 1, 19, tzinfo=UTC)
    assert moment(evening, "UTC") == "Thursday, 1\u00a0July at 7\u00a0pm"
