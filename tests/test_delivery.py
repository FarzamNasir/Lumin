"""Runs the whole delivery job on a temporary database, with a fake Resend and a fake AI."""

import json
import logging
import random
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import numpy as np
import pytest
from alembic import command
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from lumin.config import Settings
from lumin.db.models import (
    Article,
    Issue,
    IssueStatus,
    IssueStory,
    JobRun,
    JobStatus,
    Preferences,
    Source,
    SourceKind,
    Story,
    StoryStatus,
    Subscriber,
    SubscriberStatus,
    Usage,
)
from lumin.db.runs import AlreadyRunning, JobFailed
from lumin.db.session import make_engine
from lumin.delivery import __main__ as delivery_cli
from lumin.delivery import job
from lumin.delivery.mailer import (
    AlreadyAccepted,
    Email,
    Mailer,
    MailerUnavailable,
    QuotaReached,
    Rejected,
)
from lumin.delivery.render import IssueContent, Item, render, render_quiet_note
from lumin.llm import LLMUnavailable, Tokens
from lumin.matching.profile import Profile
from lumin.readers import __main__ as readers_cli
from lumin.readers import add_reader, capacity, change_schedule, profile_of, save_profile, stop
from lumin.readers.signup import SignUp, sign_up, start
from lumin.schedule import Frequency, Schedule
from lumin.topics import TREND
from tests.conftest import alembic_config, avoid

DAILY, WEEKDAYS, WEEKLY = Frequency.DAILY, Frequency.WEEKDAYS, Frequency.WEEKLY
# A Friday. In Karachi, 8 am is 03:00 UTC.
FRIDAY = datetime(2027, 1, 8, 3, tzinfo=UTC)
KARACHI = Schedule(DAILY, "Asia/Karachi")
CHIPS = Profile(wants="chips", wishes=("chips",), topics=("chips",))


class Clock:
    def __init__(self, now=FRIDAY - timedelta(hours=2)):
        self.now = now

    def __call__(self):
        return self.now


class Resend:
    """Follows Resend's documented rules for repeated keys, schedules and cancelling."""

    def __init__(self, clock):
        self.clock = clock
        self.emails = {}  # id -> what was sent
        self.keys = {}
        self.problem = {}  # address -> response to give instead
        self.lose_answers = 0  # accept the email, but fail to say so
        self.requests = 0

    def client(self):
        return httpx.Client(transport=httpx.MockTransport(self._answer))

    def _answer(self, request):
        self.requests += 1
        path = request.url.path.split("/")[2:]
        if request.method == "GET":
            return httpx.Response(200, json={"last_event": self.emails[path[0]]["event"]})
        if path and path[-1] == "cancel":
            email = self.emails[path[0]]
            if email["at"] <= self.clock():
                return httpx.Response(422, json={"name": "validation_error"})
            email["event"] = "canceled"
            return httpx.Response(200, json={"id": path[0]})
        body = json.loads(request.content)
        if problem := self.problem.get(body["to"][0]) or self.problem.get("*"):
            return httpx.Response(problem[0], json={"name": problem[1], "message": body["to"][0]})
        key = request.headers["idempotency-key"]
        if key in self.keys:
            first_id, first_body = self.keys[key]
            if first_body != body:
                return httpx.Response(409, json={"name": "invalid_idempotent_request"})
            return httpx.Response(200, json={"id": first_id})
        at = body.get("scheduled_at")
        at = datetime.fromisoformat(at) if at else self.clock()
        assert at >= self.clock(), "Resend can't schedule an email in the past"
        email_id = f"email-{len(self.emails)}"
        self.emails[email_id] = body | {"at": at, "event": "scheduled"}
        self.keys[key] = (email_id, body)
        if self.lose_answers:
            self.lose_answers -= 1
            raise httpx.ReadTimeout("no answer")
        return httpx.Response(200, json={"id": email_id})

    def arrived(self, to=None):
        """What really reached people."""
        return [
            email
            for email in self.emails.values()
            if email["event"] != "canceled" and to in (None, email["to"][0])
        ]


class FakeAI:
    """Finds every story a good match, except where a test says otherwise."""

    def __init__(self):
        self.calls_left = 1000
        self.used = []
        self.down = False
        self.poor = ()
        self.summary = "It is made by Acme."
        self.reading = {}

    def ask(self, purpose, instructions, content, answer, max_output):
        if self.down:
            raise LLMUnavailable("down")
        self.used.append(Tokens(purpose, 1000, 200))
        if purpose == "profile":
            names = ("wishes", "interests", "topics", "companies", "news_types", "avoided")
            nothing = dict.fromkeys(names, []) | {"technical": "unspecified"}
            return answer.model_validate(nothing | self.reading)
        if purpose == "summary":
            stories = [
                {
                    "number": number,
                    "enough_information": True,
                    "headline": "A chip was released",
                    "summary": self.summary,
                    "why_it_matters": "",
                }
                for number in range(1, content.count("=== STORY") + 1)
            ]
            return answer.model_validate({"stories": stories})
        ratings = []
        for line in content.split("STORIES:\n")[1].splitlines():
            number, _, _, headline, _ = line.split(" | ")
            poor = any(word in headline for word in self.poor)
            fit = 1 if poor else 8
            ratings.append({"number": int(number), "wish": 1, "avoided": "none", "fit": fit})
        return answer.model_validate({"ratings": ratings})


@pytest.fixture(scope="module")
def delivery_engine(fresh_database):
    url = fresh_database("delivery")
    command.upgrade(alembic_config(url), "head")
    engine = make_engine(url)
    yield engine
    engine.dispose()


class World:
    """Everything around the delivery job."""

    def __init__(self, engine):
        self.sessions = lambda: Session(engine, expire_on_commit=False)
        self.clock = Clock()
        self.resend = Resend(self.clock)
        self.ai = FakeAI()
        self.stories = 0

    def run(self, **changes):
        settings = {"llm": self.ai, "client": httpx.Client(transport=self.web())} | changes
        mailer = Mailer(
            "key", "Lumin <news@x.test>", client=self.resend.client(), sleep=lambda _: None
        )
        # A real run ends long before the next one starts.
        with self.sessions() as session, session.begin():
            session.execute(text("UPDATE job_runs SET status = 'failed' WHERE status = 'running'"))
        return job.run(
            self.sessions,
            settings["llm"],
            mailer,
            "https://lumin.test/",
            client=settings["client"],
            clock=self.clock,
        )

    @staticmethod
    def web():
        page = "<html><body><article><p>" + "Acme released a chip. " * 60 + "</p></article></body>"
        return httpx.MockTransport(lambda _: httpx.Response(200, text=page))

    def reader(self, email="sam@x.test", schedule=KARACHI, profile=CHIPS, name="Sam", joined=None):
        joined = joined or FRIDAY - timedelta(hours=20)
        with self.sessions() as session, session.begin():
            return add_reader(session, email, name, schedule, profile, joined).id

    def story(self, headline="", hours_ago=3, **changes):
        self.stories += 1
        vector = np.zeros(384)
        vector[self.stories % 384] = 1
        values = {
            "headline": headline or f"Chip story {self.stories}",
            "summary": "A summary. With more detail.",
            "url": f"https://news.test/{self.stories}",
            "status": StoryStatus.READY,
            "importance": 50,
            "topics": ["chips"],
            "news_type": "report",
            "embedding": vector.tolist(),
            "ready_at": self.clock() - timedelta(hours=hours_ago),
        }
        with self.sessions() as session, session.begin():
            story = Story(**(values | changes))
            session.add(story)
            session.flush()
            return story.id

    def article(self, story_id):
        with self.sessions() as session, session.begin():
            kind = SourceKind.JOURNALISM
            source = Source(slug="s", name="S", kind=kind, fetcher="rss", url="https://s", trust=4)
            session.add(source)
            session.flush()
            url = "https://news.test/chip"
            session.add(Article(source_id=source.id, story_id=story_id, url=url, title="A chip"))

    def get(self, table, *where):
        with self.sessions() as session:
            return list(session.scalars(select(table).where(*where)))

    def change(self, reader_id, action):
        with self.sessions() as session, session.begin():
            return action(session, session.get_one(Subscriber, reader_id))


@pytest.fixture
def world(delivery_engine):
    with delivery_engine.begin() as connection:
        connection.execute(
            text("TRUNCATE sources, articles, stories, subscribers, usage_log, job_runs CASCADE")
        )
        connection.execute(text("TRUNCATE attempts"))
    return World(delivery_engine)


# ── The normal path ─────────────────────────────────────────────────────────


def test_an_issue_arrives_at_exactly_the_right_time(world):
    reader = world.reader()
    world.story("A new chip", why_it_matters="It is fast.")
    stats = world.run()

    [email] = world.resend.arrived()
    assert email["at"] == FRIDAY
    assert email["to"] == ["sam@x.test"]
    assert email["subject"] == "A new chip"
    assert "Hi Sam, here is 1 story for you today." in email["text"]
    assert "You asked for chips" in email["html"]
    [subscriber] = world.get(Subscriber)
    assert email["headers"]["List-Unsubscribe"] == (
        f"<https://lumin.test/unsubscribe/{subscriber.manage_token}>"
    )
    assert subscriber.next_send_at == FRIDAY + timedelta(days=1)
    assert subscriber.covered_until == world.clock()
    [issue] = world.get(Issue)
    assert (issue.status, issue.subscriber_id) == (IssueStatus.SCHEDULED, reader)
    assert (stats["due"], stats["sent"], stats["failed"]) == (1, 1, 0)
    [run] = world.get(JobRun)
    assert (run.status, run.stats["sent"], run.stats["ai_calls"]) == (JobStatus.SUCCEEDED, 1, 1)


def test_nobody_is_due_yet(world):
    world.reader()
    world.story()
    world.clock.now = FRIDAY - timedelta(hours=3, minutes=1)
    assert world.run()["due"] == 0
    assert world.resend.requests == 0


def test_running_twice_sends_nothing_extra(world):
    world.reader()
    world.story()
    world.run()
    stats = world.run()
    assert (stats["due"], stats["sent"]) == (0, 0)
    assert len(world.resend.arrived()) == 1


def test_two_weeks_with_unreliable_runs(world):
    """Every reader gets every issue at 8 am their time, whatever GitHub does."""
    chance = random.Random(3)  # noqa: S311
    start = datetime(2027, 3, 7, 12, tzinfo=UTC)  # US clocks change on 14 March
    readers = {
        "daily@x.test": Schedule(DAILY, "Asia/Kolkata"),
        "weekdays@x.test": Schedule(WEEKDAYS, "America/New_York"),
        "weekly@x.test": Schedule(WEEKLY, "Asia/Tokyo", weekly_day=6),
    }
    world.clock.now = start
    for email, schedule in readers.items():
        world.reader(email, schedule, joined=start)

    skipped_in_a_row = 0
    for hour in range(15 * 24):
        world.clock.now = start + timedelta(hours=hour, minutes=chance.randint(0, 40))
        if hour % 2 == 0:
            world.story(hours_ago=0)
        # Up to two runs in a row never start, and some start twice.
        if chance.random() < 0.3 and skipped_in_a_row < 2:
            skipped_in_a_row += 1
            continue
        skipped_in_a_row = 0
        for _ in range(chance.choice([1, 1, 2])):
            world.run()

    ends = world.clock()
    expected = {
        "daily@x.test": [date(2027, 3, 8) + timedelta(days=n) for n in range(15)],
        # They joined at 7 am on a Sunday, so their first issue comes an hour later.
        "weekdays@x.test": [
            date(2027, 3, 7),
            *(
                day
                for n in range(15)
                if (day := date(2027, 3, 8) + timedelta(days=n)).weekday() < 5
            ),
        ],
        # The first issue comes the next morning. That is Monday, so Sunday is far enough.
        "weekly@x.test": [date(2027, 3, 8), date(2027, 3, 14), date(2027, 3, 21)],
    }
    for email, schedule in readers.items():
        zone = ZoneInfo(schedule.timezone)
        times = [sent["at"].astimezone(zone) for sent in world.resend.arrived(email)]
        assert {(time.hour, time.minute) for time in times} == {(8, 0)}
        days = [time.date() for time in times if time < ends]
        assert days == [
            day
            for day in expected[email]
            if datetime(day.year, day.month, day.day, 8, tzinfo=zone) < ends
        ]
    with world.sessions() as session:
        repeats = session.execute(
            select(IssueStory.subscriber_id, IssueStory.story_id)
            .group_by(IssueStory.subscriber_id, IssueStory.story_id)
            .having(func.count() > 1)
        ).all()
    assert repeats == []


def test_an_issue_covers_everything_since_the_last_one(world):
    world.reader()
    world.story("Before")
    world.run()
    world.clock.now = FRIDAY - timedelta(hours=1)
    world.story("Between preparing and arriving", hours_ago=0)
    world.clock.now = FRIDAY + timedelta(hours=22)
    world.story("After")
    world.run()
    _, second = world.resend.arrived()
    assert "Between preparing and arriving" in second["text"]
    assert "After" in second["text"]
    assert "Before" not in second["text"]


def test_a_story_is_never_sent_twice_to_the_same_reader(world):
    world.reader()
    story_id = world.story("Seen")
    world.run()
    world.clock.now = FRIDAY + timedelta(hours=22)
    with world.sessions() as session, session.begin():  # say, because it was updated
        session.get_one(Story, story_id).ready_at = FRIDAY + timedelta(hours=1)
    assert world.run()["quiet"] == 1


# ── When something goes wrong ───────────────────────────────────────────────


def test_stopping_right_after_sending_does_not_send_twice(world, monkeypatch):
    world.reader()
    world.story()
    real = job.next_slot
    monkeypatch.setattr(job, "next_slot", lambda *_: 1 / 0)  # after sending, before saving
    with pytest.raises(JobFailed):
        world.run()
    monkeypatch.setattr(job, "next_slot", real)
    assert world.get(Issue)[0].status is IssueStatus.BUILDING
    world.clock.now += timedelta(hours=1)
    world.run()
    assert len(world.resend.arrived()) == 1
    assert world.get(Issue)[0].resend_id == "email-0"
    assert world.get(Subscriber)[0].next_send_at == FRIDAY + timedelta(days=1)


def test_a_lost_answer_does_not_send_twice(world):
    world.reader()
    world.story()
    world.resend.lose_answers = 1
    assert world.run()["sent"] == 1
    assert len(world.resend.arrived()) == 1


def test_an_accepted_issue_counts_as_sent_even_if_its_stories_changed_since(world):
    world.reader()
    story_id = world.story()
    real_send = Mailer.send

    def give_up(self, *args, **options):
        real_send(self, *args, **options)
        raise MailerUnavailable("no answer")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Mailer, "send", give_up)
        with pytest.raises(JobFailed):
            world.run()
    with world.sessions() as session, session.begin():
        session.get_one(Story, story_id).headline = "A better headline"
    assert world.run()["sent"] == 1
    assert len(world.resend.arrived()) == 1
    [issue] = world.get(Issue)
    assert (issue.status, issue.resend_id) == (IssueStatus.SCHEDULED, None)


def test_an_issue_waits_for_the_ai_while_there_is_time(world):
    world.reader()
    world.story("Good guess")
    world.story("Not important enough to guess", importance=30)
    world.ai.down = True
    stats = world.run()
    assert (stats["waiting"], stats["sent"], stats["failed"]) == (1, 0, 0)
    assert world.get(Issue)[0].attempts == 0

    world.clock.now = FRIDAY - timedelta(hours=1)
    assert world.run()["sent"] == 1  # the last chance, so without the AI
    [email] = world.resend.arrived()
    assert email["at"] == FRIDAY
    assert "Good guess" in email["text"]
    assert "Not important" not in email["text"]


def test_one_readers_problem_does_not_affect_others(world):
    world.reader("bad@x.test")
    world.reader("good@x.test")
    world.story()
    world.resend.problem = {"bad@x.test": (422, "validation_error")}
    stats = world.run()
    assert (stats["sent"], stats["failed"]) == (1, 1)
    assert len(world.resend.arrived("good@x.test")) == 1

    world.resend.problem = {}
    assert world.run()["sent"] == 1
    assert world.resend.arrived("bad@x.test")[0]["at"] == FRIDAY


def test_a_hopeless_issue_is_given_up(world):
    schedule = Schedule(WEEKLY, "Asia/Karachi", weekly_day=4)
    world.reader(schedule=schedule)
    world.story()
    world.resend.problem = {"*": (422, "validation_error")}
    for _ in range(job.MAX_ATTEMPTS):
        with pytest.raises(JobFailed):
            world.run()
    world.run()
    [issue] = world.get(Issue)
    assert (issue.status, issue.error) == (IssueStatus.FAILED, job.KEEPS_FAILING)
    assert world.get(IssueStory) == []  # so the next issue can include them
    assert world.get(Subscriber)[0].next_send_at == FRIDAY + timedelta(days=7)


def test_a_broken_key_stops_the_run_and_costs_no_attempts(world):
    world.reader("a@x.test")
    world.reader("b@x.test")
    world.story()
    world.resend.problem = {"*": (403, "suspended_api_key")}
    with pytest.raises(JobFailed):
        world.run()
    assert [issue.attempts for issue in world.get(Issue)] == [0, 0]
    [run] = world.get(JobRun)
    assert (run.status, run.stats["waiting"]) == (JobStatus.FAILED, 2)


@pytest.mark.parametrize(
    ("frequency", "hours_late", "sent"),
    [(DAILY, 5, True), (DAILY, 7, False), (WEEKDAYS, 7, False), (WEEKLY, 30, True)],
)
def test_late_issues(world, frequency, hours_late, sent):
    world.reader(schedule=Schedule(frequency, "Asia/Karachi", weekly_day=4))
    world.clock.now = FRIDAY + timedelta(hours=hours_late)
    world.story()
    stats = world.run()
    assert (stats["sent"], stats["late"]) == ((1, 0) if sent else (0, 1))
    assert [email["at"] for email in world.resend.arrived()] == [world.clock()] * sent
    assert world.get(Subscriber)[0].next_send_at > world.clock()


def test_stories_from_a_skipped_issue_come_in_the_next_one(world):
    world.reader()
    world.clock.now = FRIDAY - timedelta(hours=1)
    world.story("Missed")
    world.clock.now = FRIDAY + timedelta(hours=7)
    world.run()
    world.clock.now = FRIDAY + timedelta(hours=22)
    world.run()
    assert "Missed" in world.resend.arrived()[0]["text"]


def test_a_long_run_sends_what_is_ready(world):
    for number in range(4):
        world.reader(f"{number}@x.test")
    world.story()
    real_ask = world.ai.ask

    def slow(*args):
        world.clock.now += timedelta(minutes=7)
        return real_ask(*args)

    world.ai.ask = slow
    stats = world.run()
    assert (stats["sent"], stats["waiting"]) == (2, 2)
    world.ai.ask = real_ask
    assert world.run()["sent"] == 2


def test_only_one_run_at_a_time(world):
    with world.sessions() as session, session.begin():
        session.add(JobRun(job="delivery", started_at=world.clock()))
        session.add(JobRun(job="newsroom", started_at=world.clock()))
    with pytest.raises(AlreadyRunning):
        job.run(world.sessions, world.ai, None, "", clock=world.clock)


# ── Quiet days ──────────────────────────────────────────────────────────────


def test_nothing_good_means_no_email(world):
    world.reader()
    world.story("Dull")
    world.ai.poor = ("Dull",)
    stats = world.run()
    assert (stats["sent"], stats["quiet"]) == (0, 1)
    assert world.resend.emails == {}
    [issue] = world.get(Issue)
    assert (issue.status, issue.error) == (IssueStatus.SKIPPED, job.NOTHING_GOOD)
    [reader] = world.get(Subscriber)
    assert (reader.next_send_at, reader.covered_until) == (FRIDAY + timedelta(days=1), None)


def test_a_long_silence_is_explained_once(world):
    world.reader()
    world.ai.poor = ("Dull",)
    subjects = []
    for day in range(8):
        world.clock.now = FRIDAY + timedelta(days=day, hours=-2)
        world.story("Dull")
        if day == 6:
            world.story("Great")
        before = len(world.resend.emails)
        world.run()
        new = list(world.resend.emails.values())[before:]
        subjects.append([email["subject"] for email in new])
        if day < 6:  # a note covers nothing, so the next issue still looks back this far
            assert world.get(Subscriber)[0].covered_until is None
    quiet = "It's been quiet for the topics you follow"
    assert subjects == [[], [], [quiet], [], [], [], ["Great"], []]


def test_a_silence_caused_by_the_ai_is_not_blamed_on_the_news(world):
    world.reader(profile=Profile(wants="chips", avoids="war", wishes=("chips",), topics=("chips",)))
    world.ai.poor = ("Dull",)
    reasons = []
    for day, down in enumerate([False, False, True, False]):
        world.clock.now = FRIDAY + timedelta(days=day, hours=-1)
        world.story("Dull")
        world.ai.down = down
        assert world.run()["quiet"] == 1
        reasons.append(max(world.get(Issue), key=lambda issue: issue.slot_at).error)
    assert world.resend.emails == {}
    assert reasons == [job.NOTHING_GOOD, job.NOTHING_GOOD, job.NOTHING_CLEAR, job.NOTHING_GOOD]


# ── Readers who leave or change something ───────────────────────────────────


def test_leaving_cancels_the_issue_that_is_waiting(world):
    reader = world.reader()
    world.story()
    world.run()
    world.change(reader, lambda s, r: stop(s, r, SubscriberStatus.UNSUBSCRIBED))
    assert world.run()["cancelled"] == 1
    assert world.resend.arrived() == []
    assert world.get(Issue)[0].status is IssueStatus.CANCELLED
    assert world.get(IssueStory) == []


def test_leaving_while_an_issue_is_being_sent_still_cancels_it(world):
    reader = world.reader()
    world.story()
    real_send = Mailer.send

    def leave_meanwhile(self, *args, **options):
        world.change(reader, lambda s, r: stop(s, r, SubscriberStatus.UNSUBSCRIBED))
        return real_send(self, *args, **options)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Mailer, "send", leave_meanwhile)
        world.run()
    assert world.resend.arrived() == []
    assert world.get(Subscriber)[0].next_send_at is None


def test_leaving_while_stories_are_being_chosen_sends_nothing(world):
    reader = world.reader()
    world.story()
    real_ask = world.ai.ask

    def leave_meanwhile(*args):
        world.change(reader, lambda s, r: stop(s, r, SubscriberStatus.UNSUBSCRIBED))
        return real_ask(*args)

    world.ai.ask = leave_meanwhile
    world.run()
    assert world.resend.requests == 0


def forget(session, reader):
    session.delete(reader)


@pytest.mark.parametrize("timezone", ["Asia/Kolkata", "Asia/Kabul"])  # due before and after
def test_deleting_everything_while_stories_are_being_chosen_sends_nothing(world, timezone):
    reader, other = world.reader(), world.reader("zoe@x.test", Schedule(DAILY, timezone))
    world.story()
    real_ask = world.ai.ask

    def disappear(*args):
        world.ai.ask = real_ask
        world.change(reader, forget)
        return real_ask(*args)

    world.ai.ask = disappear
    stats = world.run()
    assert (stats["failed"], stats["sent"]) == (0, 1)
    assert [email["to"] for email in world.resend.arrived()] == [["zoe@x.test"]]
    assert [person.id for person in world.get(Subscriber)] == [other]


def test_deleting_everything_while_an_issue_is_being_sent_still_cancels_it(world):
    reader = world.reader()
    world.story()
    real_send = Mailer.send

    def disappear(self, *args, **options):
        world.change(reader, forget)
        return real_send(self, *args, **options)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Mailer, "send", disappear)
        stats = world.run()
    assert stats["failed"] == 0
    assert world.resend.arrived() == []


def test_a_new_schedule_does_not_restart_a_reader_who_left(world):
    reader = world.reader()
    world.change(reader, lambda s, r: stop(s, r, SubscriberStatus.UNSUBSCRIBED))
    weekly = Schedule(WEEKLY, "Asia/Tokyo")
    world.change(reader, lambda s, r: change_schedule(s, r, weekly, world.clock()))
    assert world.get(Subscriber)[0].next_send_at is None


def test_a_new_schedule_replaces_an_unfinished_issue(world):
    reader = world.reader()
    world.story()
    world.ai.down = True
    world.run()
    tokyo = Schedule(WEEKLY, "Asia/Tokyo", weekly_day=0)
    world.change(reader, lambda s, r: change_schedule(s, r, tokyo, world.clock()))
    world.ai.down = False
    assert world.run()["sent"] == 0
    assert world.get(Issue)[0].status is IssueStatus.CANCELLED
    monday = datetime(2027, 1, 10, 23, tzinfo=UTC)
    assert world.get(Subscriber)[0].next_send_at == monday


def test_a_new_schedule_keeps_a_gap_after_the_last_issue(world):
    reader = world.reader()
    world.story()
    world.run()
    honolulu = Schedule(DAILY, "Pacific/Honolulu")  # 8 am there is 18:00 UTC
    world.change(reader, lambda s, r: change_schedule(s, r, honolulu, world.clock()))
    assert world.get(Subscriber)[0].next_send_at == datetime(2027, 1, 8, 18, tzinfo=UTC)
    berlin = Schedule(DAILY, "Europe/Berlin")  # 07:00 UTC, only four hours later
    world.change(reader, lambda s, r: change_schedule(s, r, berlin, world.clock()))
    assert world.get(Subscriber)[0].next_send_at == datetime(2027, 1, 9, 7, tzinfo=UTC)


def test_coming_back_on_the_same_day_starts_fresh(world):
    reader = world.reader()
    world.story()
    world.run()
    world.change(reader, lambda s, r: stop(s, r, SubscriberStatus.UNSUBSCRIBED))
    world.run()

    def come_back(session, reader):
        reader.next_send_at, reader.status = FRIDAY, SubscriberStatus.ACTIVE

    world.change(reader, come_back)
    world.run()
    assert world.get(Issue)[0].status is IssueStatus.CANCELLED
    assert world.get(Subscriber)[0].next_send_at == FRIDAY + timedelta(days=1)


def test_something_blocked_after_choosing_is_still_left_out(world):
    """A summary written at the last moment can mention what a title didn't."""
    profile = Profile(wants="chips", avoids="Acme", wishes=("chips",), blocked_terms=("Acme",))
    world.reader(profile=profile)
    first = world.story("Fine")
    world.article(world.story("No summary yet", summary=None))
    world.run()
    [email] = world.resend.arrived()
    assert "Fine" in email["text"]
    assert "Acme" not in email["text"] + email["html"]
    assert [row.story_id for row in world.get(IssueStory)] == [first]


def test_an_issue_includes_trends_and_never_the_same_one_twice(world):
    world.reader()
    world.story("A new chip")
    world.story("Looped models", news_type=TREND, why_it_matters="Two labs built one.")
    world.run()
    [email] = world.resend.arrived()
    assert "TRENDING IN AI\n\nLooped models" in email["text"]
    assert "Why now: Two labs built one." in email["text"]
    assert email["subject"] == "A new chip"

    world.clock.now += timedelta(days=1)
    world.story("Another chip")
    world.run()
    assert "Looped models" not in world.resend.arrived()[1]["text"]


def test_trends_alone_are_not_worth_an_email(world):
    reader = world.reader()
    world.story("Looped models", news_type=TREND)
    assert world.run()["quiet"] == 1
    # The only story becomes blocked after it was chosen, which leaves a trend behind.
    world.clock.now += timedelta(days=1)
    world.story("A new chip")

    def block(session, subscriber):
        settings = session.get_one(Preferences, subscriber.id)
        settings.blocked_terms = ["A new chip"]

    world.resend.problem = {"*": (500, "down")}
    with pytest.raises(JobFailed):
        world.run()
    world.change(reader, block)
    world.resend.problem = {}
    assert world.run()["quiet"] == 1
    assert world.resend.emails == {}


def test_trends_do_not_hide_a_newsroom_that_stopped(world, caplog):
    world.reader()
    world.story("Old", hours_ago=30)
    world.story("Looped models", news_type=TREND)
    world.run()
    assert "nothing for over a day" in caplog.text


def test_chosen_stories_get_a_missing_summary(world):
    world.reader()
    story_id = world.story("No summary yet", summary=None, importance=20)
    world.article(story_id)
    with world.sessions() as session, session.begin():  # older than the newsroom looks back
        session.get_one(Story, story_id).updated_at = FRIDAY - timedelta(days=9)
    world.run()
    assert "It is made by Acme." in world.resend.arrived()[0]["text"]


def test_an_issue_goes_out_even_if_summaries_fail(world):
    world.reader()
    world.article(world.story("No summary yet", summary=None))
    broken = httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(500)))
    assert world.run(client=broken)["sent"] == 1
    assert "No summary yet" in world.resend.arrived()[0]["text"]


# ── What Resend reports back ────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("event", "issue_status", "reader_status"),
    [
        ("delivered", IssueStatus.DELIVERED, SubscriberStatus.ACTIVE),
        ("opened", IssueStatus.DELIVERED, SubscriberStatus.ACTIVE),
        ("delivery_delayed", IssueStatus.SCHEDULED, SubscriberStatus.ACTIVE),
        ("failed", IssueStatus.FAILED, SubscriberStatus.ACTIVE),
        ("bounced", IssueStatus.FAILED, SubscriberStatus.BLOCKED),
        ("complained", IssueStatus.FAILED, SubscriberStatus.BLOCKED),
    ],
)
def test_what_happened_to_an_issue(world, event, issue_status, reader_status):
    world.reader()
    world.story()
    world.run()
    world.resend.emails["email-0"]["event"] = event
    world.clock.now = FRIDAY + timedelta(hours=1)
    world.run()
    assert world.get(Issue)[0].status is issue_status
    [reader] = world.get(Subscriber)
    assert reader.status is reader_status
    assert (reader.next_send_at is None) == (reader_status is SubscriberStatus.BLOCKED)


# ── Limits and privacy ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("sent", "when", "allowed"),
    [
        (90, FRIDAY - timedelta(hours=2, minutes=30), False),
        (89, FRIDAY - timedelta(hours=2, minutes=30), True),
        (90, FRIDAY - timedelta(hours=4), True),  # before midnight UTC
        (2850, FRIDAY - timedelta(days=5), False),
        (2850, FRIDAY - timedelta(days=9), True),  # last month
    ],
)
def test_the_email_allowance(world, sent, when, allowed):
    world.reader()
    world.story()
    with world.sessions() as session, session.begin():
        session.add(Usage(provider="resend", purpose="issue", requests=sent, occurred_at=when))
    stats = world.run()  # a full day is normal, so it isn't a failure
    assert (stats["sent"], stats["waiting"]) == ((1, 0) if allowed else (0, 1))


def test_the_allowance_counts_the_day_an_issue_arrives(world):
    """Issues for the early morning are handed over the evening before."""
    world.reader()
    world.story()
    with world.sessions() as session, session.begin():
        for number in range(capacity.ISSUES_PER_DAY):
            other = Subscriber(
                email=f"{number}@y.test",
                name="",
                timezone="UTC",
                frequency=DAILY,
                manage_token=f"t{number}",
            )
            session.add(other)
            session.flush()
            session.add(
                Issue(
                    subscriber_id=other.id,
                    frequency=DAILY,
                    slot_at=FRIDAY + timedelta(hours=5),
                    covers_from=FRIDAY - timedelta(days=1),
                    covers_until=FRIDAY,
                    status=IssueStatus.SCHEDULED,
                )
            )
    assert world.run()["waiting"] == 1


@pytest.mark.parametrize(("issues", "letters", "allowed"), [(80, 19, True), (80, 20, False)])
def test_letters_and_issues_share_the_daily_limit(world, issues, letters, allowed):
    world.reader()
    world.story()
    with world.sessions() as session, session.begin():
        for purpose, sent in (("issue", issues), ("letter", letters)):
            when = world.clock()
            session.add(Usage(provider="resend", purpose=purpose, requests=sent, occurred_at=when))
    assert world.run()["sent"] == (1 if allowed else 0)


def test_letters_do_not_use_up_the_places_for_issues(world):
    world.reader()
    world.story()
    with world.sessions() as session, session.begin():
        letters = Usage(provider="resend", purpose="letter", requests=9, occurred_at=world.clock())
        issues = Usage(provider="resend", purpose="issue", requests=89, occurred_at=world.clock())
        session.add_all([letters, issues])
    assert world.run()["sent"] == 1


# ── People who signed up on the website ─────────────────────────────────────


def test_a_waiting_reader_starts_when_there_is_room(world, monkeypatch):
    monkeypatch.setattr(capacity, "ROOM_PER_DAY", 1)
    world.story()
    first = world.reader()
    with world.sessions() as session, session.begin():
        sign_up(session, SignUp("zoe@x.test", "Zoe", KARACHI, CHIPS), world.clock())
        zoe = session.scalars(select(Subscriber).where(Subscriber.email == "zoe@x.test")).one()
        start(session, zoe, world.clock())
    stats = world.run()
    assert (stats["started"], stats["waiting_list"]) == (0, 1)
    world.change(first, lambda s, r: stop(s, r, SubscriberStatus.UNSUBSCRIBED))
    stats = world.run()
    assert (stats["started"], stats["waiting_list"]) == (1, 0)
    assert [email["at"] for email in world.resend.arrived("zoe@x.test")] == [FRIDAY]


def unread(world, reader, wants="robots", avoids="", **switches):
    """Someone described what they want while the AI wasn't available."""
    profile = Profile(wants=wants, avoids=avoids, **switches)
    world.change(reader, lambda s, r: save_profile(s, r, profile, needs_reading=True))


def test_a_new_description_is_read_before_the_next_issue(world):
    unread(world, world.reader(), big_news=False, trends=False)
    world.story("Robots walk", topics=["robotics"])
    world.ai.reading = {"wishes": ["walking robots"], "topics": ["robotics"]}
    world.run()
    [email] = world.resend.arrived()
    assert "You asked for walking robots" in email["text"]
    [saved] = world.get(Preferences)
    assert (saved.needs_reading, saved.topics) == (False, ["robotics"])
    assert (saved.wants, saved.big_news, saved.trends) == ("robots", False, False)
    world.run()
    assert [use.purpose for use in world.ai.used].count("profile") == 1


def test_stories_are_never_chosen_from_an_unread_description(world):
    """The settings might still allow something that they no longer want to see."""
    unread(world, world.reader(), avoids="chips")
    world.story("A chip", importance=90)
    world.ai.down = True
    assert world.run()["waiting"] == 1
    world.clock.now = FRIDAY - timedelta(minutes=30)
    stats = world.run()
    assert (stats["quiet"], stats["sent"], stats["failed"]) == (1, 0, 0)
    [issue] = world.get(Issue)
    assert (issue.status, issue.error) == (IssueStatus.SKIPPED, job.NOT_READ)
    assert world.get(Subscriber)[0].next_send_at == FRIDAY + timedelta(days=1)

    world.ai.down = False
    world.ai.reading = {"wishes": ["robots"], "avoided": [avoid("chips")]}
    world.story("Robots walk", hours_ago=0)
    world.clock.now = FRIDAY + timedelta(hours=22)
    world.run()
    [email] = world.resend.arrived()
    assert "Robots walk" in email["text"]
    assert "A chip" not in email["text"]


def test_a_description_that_changes_while_it_is_read_is_read_again(world):
    reader = world.reader()
    unread(world, reader, "robots")
    world.story()
    real_ask = world.ai.ask

    def change_mind(*args):
        world.ai.ask = real_ask
        unread(world, reader, "chips")
        return real_ask(*args)

    world.ai.ask = change_mind
    world.ai.reading = {"wishes": ["whatever they wrote"]}
    world.run()
    [saved] = world.get(Preferences)
    assert (saved.wants, saved.wishes, saved.needs_reading) == ("chips", [], True)
    world.run()
    [saved] = world.get(Preferences)
    assert (saved.wishes, saved.needs_reading) == (["whatever they wrote"], False)


def test_logs_never_name_a_reader(world, caplog):
    caplog.set_level(logging.DEBUG)
    world.reader("private@x.test", name="Zebedee")
    world.reader("bounced@x.test", name="Zebedee")
    world.story()
    world.resend.problem = {"private@x.test": (422, "validation_error")}
    world.run()
    world.resend.emails["email-0"]["event"] = "bounced"
    world.clock.now = FRIDAY + timedelta(hours=1)
    with pytest.raises(JobFailed):
        world.run()
    assert "validation_error" in caplog.text
    recorded = caplog.text + "".join(f"{r.error}{r.stats}" for r in world.get(JobRun))
    recorded += "".join(str(issue.error) for issue in world.get(Issue))
    assert "x.test" not in recorded
    assert "Zebedee" not in recorded


# ── The command ────────────────────────────────────────────────────────────


def _settings(**values):
    return Settings(_env_file=None, database_url="postgresql://x/x", groq_api_key="k", **values)


@pytest.mark.parametrize(
    ("result", "code"),
    [
        ({"sent": 2}, 0),
        (AlreadyRunning(), 0),
        (JobFailed("no issue"), 1),
        (KeyError("a@x.test"), 1),
    ],
)
def test_the_command_reports_success_and_failure(monkeypatch, tmp_path, caplog, result, code):
    def fake_run(sessions, llm, mailer, base_url):
        if isinstance(result, Exception):
            raise result
        return result

    page = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(page))
    settings = _settings(resend_api_key="key")
    monkeypatch.setattr(delivery_cli, "get_settings", lambda: settings)
    monkeypatch.setattr(delivery_cli.job, "run", fake_run)
    assert delivery_cli.main() == code
    assert page.exists() == isinstance(result, dict)
    assert "a@x.test" not in caplog.text


def test_the_command_needs_a_key(monkeypatch):
    settings = _settings(resend_api_key="")
    monkeypatch.setattr(delivery_cli, "get_settings", lambda: settings)
    assert delivery_cli.main() == 1


# ── The email client ────────────────────────────────────────────────────────

EMAIL = Email("sam@x.test", "Hello", "<p>Hi</p>", "Hi", "https://lumin.test/u/1")


def mailer(*answers):
    queue, requests, waits = list(answers), [], []

    def answer(request):
        requests.append(request)
        result = queue.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    client = httpx.Client(transport=httpx.MockTransport(answer))
    return Mailer("key", "Lumin <n@x.test>", client=client, sleep=waits.append), requests, waits


def failure(status, name, **headers):
    return httpx.Response(status, json={"name": name, "message": "sam@x.test"}, headers=headers)


ACCEPTED = httpx.Response(200, json={"id": "abc"})


def test_a_request_has_everything_resend_needs():
    client, requests, _ = mailer(ACCEPTED)
    assert client.send(EMAIL, "issue/1", FRIDAY) == "abc"
    [request] = requests
    body = json.loads(request.content)
    assert request.headers["idempotency-key"] == "issue/1"
    assert body["scheduled_at"] == "2027-01-08T03:00:00+00:00"
    assert body["headers"]["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
    client, requests, _ = mailer(ACCEPTED)
    client.send(EMAIL, "issue/1")
    assert "scheduled_at" not in json.loads(requests[0].content)


@pytest.mark.parametrize(
    "problem",
    [
        httpx.ConnectError("x"),
        failure(500, "internal_server_error"),
        failure(429, "rate_limit_exceeded", **{"retry-after": "3"}),
        failure(409, "concurrent_idempotent_requests"),
    ],
)
def test_passing_problems_are_tried_again_with_the_same_key(problem):
    client, requests, waits = mailer(problem, ACCEPTED)
    assert client.send(EMAIL, "issue/1") == "abc"
    assert [request.headers["idempotency-key"] for request in requests] == ["issue/1"] * 2
    assert len(waits) == 1


@pytest.mark.parametrize(
    ("answer", "error"),
    [
        (failure(429, "daily_quota_exceeded"), QuotaReached),
        (failure(429, "monthly_quota_exceeded"), QuotaReached),
        (failure(409, "invalid_idempotent_request"), AlreadyAccepted),
        (failure(401, "restricted_api_key"), MailerUnavailable),
        (failure(403, "validation_error"), MailerUnavailable),
        (failure(422, "validation_error"), Rejected),
        (httpx.Response(400, text="not JSON"), Rejected),
        (failure(429, "rate_limit_exceeded", **{"retry-after": "900"}), MailerUnavailable),
    ],
)
def test_other_problems_are_not_repeated(answer, error):
    client, requests, _ = mailer(answer)
    with pytest.raises(error) as caught:
        client.send(EMAIL, "issue/1")
    assert type(caught.value) is error
    assert len(requests) == 1
    assert "sam@x.test" not in str(caught.value)


def test_cancelling_too_late_is_not_an_error():
    client, _, _ = mailer(httpx.Response(200, json={"id": "abc"}), failure(422, "x"))
    assert client.cancel("abc") is True
    assert client.cancel("abc") is False


# ── The email itself ────────────────────────────────────────────────────────


def issue(**changes) -> IssueContent:
    values = {
        "to": "sam@x.test",
        "name": "Sam",
        "day": date(2027, 1, 8),
        "frequency": DAILY,
        "personal": [
            Item("One", "https://www.a.test/1", "First. Second.", "Because.", "You asked")
        ],
        "big": [],
        "manage_url": "https://lumin.test/manage/t",
        "unsubscribe_url": "https://lumin.test/unsubscribe/t",
    }
    return IssueContent(**(values | changes))


def test_an_email_shows_everything():
    email = render(issue(big=[Item("Two", "https://b.test/2", "Big. Bigger.", "Why", "Big news")]))
    for version in (email.html, email.text):
        for part in ("One", "First. Second.", "Because.", "You asked", "Two", "Big."):
            assert part in version
        assert "Bigger" not in version  # big news stays short
        for link in ("https://www.a.test/1", "https://b.test/2", "/manage/t", "/unsubscribe/t"):
            assert link in version
        assert "written by AI" in version
    assert "Friday, January 8" in email.html
    assert "Read on a.test" in email.html
    assert "here are 1 story for you and 1 big story in AI today." in email.text


def test_trends_have_their_own_section():
    trend = Item("Loops", "https://c.test/3", "What it is.", "A lab did it.", "Talked about on X")
    email = render(issue(trending=[trend]))
    for version in (email.html, email.text):
        for part in ("Loops", "What it is.", "Why now:", "A lab did it.", "Talked about on X"):
            assert part in version
        assert "here are 1 story for you and 1 trending topic today." in version
    assert email.text.index("FOR YOU") < email.text.index("TRENDING IN AI")
    assert email.subject == "One"
    with pytest.raises(ValueError, match="at least one story"):
        render(issue(personal=[], trending=[trend]))


def test_text_from_others_cannot_add_html():
    bad = '<script>alert("x")</script>'
    item = Item(bad, 'https://a.test/"onclick="x', bad, bad, bad)
    html = render(issue(name=bad, personal=[item], big=[item], trending=[item])).html
    assert "<script" not in html
    assert '"onclick' not in html
    unsafe = render(issue(personal=[Item("Click", "javascript:alert(1)")])).html
    assert "javascript:" not in unsafe


@pytest.mark.parametrize(
    ("frequency", "headline", "subject"),
    [
        (DAILY, "Short", "Short"),
        (WEEKLY, "Short", "Your week in AI: Short"),
        (DAILY, "Two\nlines", "Two lines"),
        (DAILY, "word " * 30, "word " * 17 + "word…"),
    ],
)
def test_subjects(frequency, headline, subject):
    item = Item(headline, "https://a.test/1")
    assert render(issue(frequency=frequency, personal=[item])).subject == subject


def test_abbreviations_do_not_end_a_sentence():
    item = Item("Law", "https://a.test/1", "The U.S. Congress passed it. It is new.")
    text = render(issue(personal=[], big=[item])).text
    assert "The U.S. Congress passed it.\n" in text


def test_the_longest_issue_is_not_cut_off_by_gmail():
    long = Item("h" * 120, "https://a.test/" + "u" * 200, "s" * 450, "w" * 200, "r" * 110)
    html = render(issue(personal=[long] * 10, big=[long] * 2, trending=[long] * 5)).html
    assert len(html.encode()) < 102_000 * 0.6


def test_an_empty_issue_is_never_built():
    with pytest.raises(ValueError, match="at least one story"):
        render(issue(personal=[]))
    note = render_quiet_note(issue(personal=[]))
    for version in (note.html, note.text):
        assert "/manage/t" in version
        assert "written by AI" not in version


# ── Managing readers from the command line ──────────────────────────────────


@pytest.fixture
def cli(world, monkeypatch, capsys):
    monkeypatch.setattr(readers_cli, "new_session", world.sessions)
    monkeypatch.setattr(
        readers_cli,
        "_understand",
        lambda session, wants, avoids: Profile(wants=wants, avoids=avoids),
    )

    def call(*arguments):
        code = readers_cli.main(list(arguments))
        return code, capsys.readouterr().out

    return call


def test_managing_a_reader(cli, world):
    code, out = cli("add", " Sam@X.test ", "--timezone", "Asia/Karachi", "--wants", "chips")
    assert code == 0
    assert "sam@x.test: daily, next issue" in out
    assert cli("add", "sam@x.test", "--timezone", "UTC")[0] == 1  # already exists
    assert cli("change", "sam@x.test", "--timezone", "Mars/Base")[0] == 1
    code, out = cli("change", "sam@x.test", "--frequency", "weekly", "--day", "friday")
    assert "weekly on friday" in out
    assert "Friday" in out.split("next issue")[1]
    cli("change", "sam@x.test", "--avoid", "crypto", "--big-news", "off")
    with world.sessions() as session:
        profile = profile_of(session, session.scalars(select(Subscriber)).one())
    assert (profile.wants, profile.avoids, profile.big_news) == ("chips", "crypto", False)
    cli("change", "sam@x.test", "--trends", "off")
    cli("change", "sam@x.test", "--wants", "robots")
    with world.sessions() as session:
        profile = profile_of(session, session.scalars(select(Subscriber)).one())
    assert (profile.wants, profile.avoids) == ("robots", "crypto")
    assert (profile.big_news, profile.trends) == (False, False)  # new words keep the switches

    cli("now", "sam@x.test")
    assert world.get(Subscriber)[0].next_send_at <= datetime.now(UTC)
    assert "unsubscribed" in cli("stop", "sam@x.test")[1]
    assert cli("now", "sam@x.test")[0] == 1
    assert "unsubscribed" in cli("list")[1]
