"""Runs the whole newsroom job on a temporary database, with fake websites and a fake AI."""

import re
import zlib
from datetime import UTC, datetime, timedelta

import httpx
import numpy as np
import pytest
from alembic import command
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from lumin.db.models import (
    Article,
    JobRun,
    JobStatus,
    Source,
    SourceKind,
    Story,
    StoryStatus,
    Usage,
)
from lumin.db.runs import AlreadyRunning, JobFailed
from lumin.db.session import make_engine
from lumin.llm import LLMUnavailable, Tokens, UnusableAnswer
from lumin.newsroom import grouping, job, sources
from lumin.newsroom.grouping import Item, Relation, find_matches
from lumin.newsroom.report import shelf
from lumin.newsroom.sources import SourceSpec
from tests.conftest import alembic_config

NOW = datetime(2026, 12, 20, 12, tzinfo=UTC)
BODY = "OpenAI released a new model today and it is available to everyone. " * 20


def fake_embed(texts):
    """Texts sharing words get similar vectors, so tests don't need the real model."""
    vectors = np.zeros((len(texts), 384), dtype=np.float32)
    for row, value in enumerate(texts):
        for word in re.findall(r"[a-z0-9]+", value.lower()):
            vectors[row, zlib.crc32(word.encode()) % 384] += 1
    return vectors / np.maximum(np.linalg.norm(vectors, axis=1, keepdims=True), 1e-9)


class FakeAI:
    """Answers like the real AI. Tests change its settings to act out a situation."""

    def __init__(self, calls=20):
        self.calls_left = calls
        self.used = []
        self.down = False
        self.poison = ""  # any request containing this fails
        self.relation = "same_event"
        self.impact = 6
        self.news_type = "launch"
        self.seen = []

    def ask(self, purpose, instructions, content, answer, max_output):
        if self.down or self.calls_left <= 0:
            raise LLMUnavailable("down")
        self.calls_left -= 1
        if self.poison and self.poison in content:
            raise UnusableAnswer("bad JSON")
        self.used.append(Tokens(purpose, 1000, 200))
        self.seen.append((purpose, content))
        return answer.model_validate(getattr(self, f"_{purpose}")(content))

    def _grouping(self, content):
        verdicts, article = [], 0
        for line in content.splitlines():
            if new := re.match(r"NEW (\d+)", line):
                article = int(new[1])
            elif candidate := re.match(r"\s+candidate (\d+)", line):
                verdicts.append(
                    {
                        "article": article,
                        "candidate": candidate[1],
                        "new_event": "",
                        "candidate_event": "",
                        "relation": self.relation,
                    }
                )
        return {"verdicts": verdicts}

    def _triage(self, content):
        return {
            "stories": [
                {
                    "number": number,
                    "about_ai": "gardening" not in line,
                    "impact": self.impact,
                    "news_type": self.news_type,
                    "topics": ["language-models"],
                    "companies": ["OpenAI"],
                    "technical": False,
                }
                for number, line in enumerate(content.splitlines(), 1)
            ]
        }

    def _summary(self, content):
        return {
            "stories": [
                {
                    "number": number,
                    "enough_information": True,
                    "headline": "OpenAI released a new model",
                    "summary": "It is available to everyone.",
                    "why_it_matters": "People can use it today.",
                }
                for number in range(1, content.count("=== STORY") + 1)
            ]
        }


class Web:
    """Fake websites: three feeds, and an article page behind every link."""

    def __init__(self):
        self.feeds = {"lab": [], "press": [], "blog": []}
        self.broken = set()
        self.unreadable = set()
        self.votes = []

    def publish(self, feed, slug, title, hours_ago=1, description=""):
        self.feeds[feed].append((slug, title, NOW - timedelta(hours=hours_ago), description))

    def client(self):
        return httpx.Client(transport=httpx.MockTransport(self._answer))

    def _answer(self, request):
        host, path = request.url.host, request.url.path
        if host == "hn.algolia.com":
            return httpx.Response(200, json={"hits": self.votes})
        name = host.removesuffix(".test")
        if name in self.broken or path in self.unreadable:
            return httpx.Response(404)
        if path != "/feed":
            page = f"<html><body><article><p>{BODY}</p></article></body></html>"
            return httpx.Response(200, text=page)
        items = "".join(
            f"<item><title>{title}</title><link>https://{host}/{slug}</link>"
            f"<description>{description}</description>"
            f"<pubDate>{moment:%a, %d %b %Y %H:%M:%S} GMT</pubDate></item>"
            for slug, title, moment, description in self.feeds[name]
        )
        # A feed is never empty, or it would count as blocked.
        old = "<item><title>Old</title><link>https://x.test/old</link></item>"
        return httpx.Response(200, text=f'<rss version="2.0"><channel>{old}{items}</channel></rss>')


@pytest.fixture(scope="module")
def newsroom_engine(fresh_database):
    url = fresh_database("newsroom")
    command.upgrade(alembic_config(url), "head")
    engine = make_engine(url)
    yield engine
    engine.dispose()


@pytest.fixture
def sessions(newsroom_engine, monkeypatch):
    with newsroom_engine.begin() as connection:
        connection.execute(text("TRUNCATE sources, articles, stories, usage_log, job_runs CASCADE"))
    monkeypatch.setattr(grouping, "embed", fake_embed)
    monkeypatch.setattr(
        sources,
        "SOURCES",
        [
            SourceSpec("lab", "The Lab", SourceKind.LAB, 5, "https://lab.test/feed"),
            SourceSpec("press", "The Press", SourceKind.JOURNALISM, 4, "https://press.test/feed"),
            SourceSpec("blog", "A Blog", SourceKind.EXPERT, 3, "https://blog.test/feed"),
        ],
    )
    return lambda: Session(newsroom_engine, expire_on_commit=False)


@pytest.fixture
def web():
    return Web()


def run(sessions, web, ai=None, hours=0):
    return job.run(sessions, ai or FakeAI(), client=web.client(), now=NOW + timedelta(hours=hours))


def stories(sessions) -> list[Story]:
    with sessions() as session:
        return list(session.scalars(select(Story).order_by(Story.id)))


def count(sessions, table) -> int:
    with sessions() as session:
        return session.scalar(select(func.count()).select_from(table))


# ── The normal path ─────────────────────────────────────────────────────────


def test_a_story_goes_from_feeds_to_the_shelf(sessions, web):
    web.publish("press", "gpt", "OpenAI releases new model for everyone", hours_ago=2)
    web.publish("lab", "gpt", "OpenAI releases new model", hours_ago=1)
    web.votes = [{"url": "https://lab.test/gpt", "points": 400}]
    stats = run(sessions, web)

    [story] = stories(sessions)
    assert story.status is StoryStatus.READY
    assert story.summary == "It is available to everyone."
    assert story.url == "https://lab.test/gpt"  # the original, though the press was first
    assert story.topics == ["language-models"]
    assert story.importance > 6 * 7.5
    assert story.embedding is not None
    assert story.ready_at == NOW
    assert (stats["articles"], stats["new_stories"], stats["joined"]) == (2, 1, 1)
    assert stats["voted"] == 1

    with sessions() as session:
        run_record = session.scalars(select(JobRun)).one()
        assert run_record.status is JobStatus.SUCCEEDED
        assert run_record.stats["summarized"] == 1
        purposes = set(session.scalars(select(Usage.purpose)))
        assert purposes == {"grouping", "triage", "summary"}


def test_the_ai_is_told_who_did_it_and_who_only_reported_it(sessions, web):
    web.publish("press", "gpt", "OpenAI releases new model for everyone", hours_ago=2)
    web.publish("lab", "gpt", "OpenAI releases new model", hours_ago=1)
    ai = FakeAI()
    run(sessions, web, ai)
    summarized = next(content for purpose, content in ai.seen if purpose == "summary")
    assert "Announced by: The Lab\nPublished on: The Press" in summarized


def test_a_second_run_changes_nothing_and_costs_nothing(sessions, web):
    web.publish("lab", "gpt", "OpenAI releases new model")
    run(sessions, web)
    before = [(story.id, story.headline, story.importance) for story in stories(sessions)]
    ai = FakeAI()
    stats = run(sessions, web, ai, hours=3)
    assert stats["articles"] == 0
    assert ai.used == []
    assert [(story.id, story.headline, story.importance) for story in stories(sessions)] == before


def test_different_events_stay_separate(sessions, web):
    web.publish("press", "a", "OpenAI releases new model today")
    web.publish("blog", "b", "OpenAI releases new model yesterday")
    ai = FakeAI()
    ai.relation = "different"
    run(sessions, web, ai)
    assert len(stories(sessions)) == 2


def test_later_coverage_raises_the_score_without_a_new_story(sessions, web):
    web.publish("press", "a", "OpenAI releases new model")
    run(sessions, web)
    [before] = stories(sessions)
    web.publish("blog", "b", "OpenAI releases new model")
    run(sessions, web, hours=3)
    [after] = stories(sessions)
    assert after.importance > before.importance
    assert after.revision == 1
    assert after.summary == before.summary


# ── Rejecting ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("title", "changes"),
    [
        ("A guide to gardening", {}),
        ("OpenAI news this week", {"news_type": "roundup"}),
        ("OpenAI opens a cafe", {"impact": 2}),
    ],
)
def test_unsuitable_stories_are_rejected(sessions, web, title, changes):
    web.publish("press", "a", title)
    ai = FakeAI()
    vars(ai).update(changes)
    run(sessions, web, ai)
    [story] = stories(sessions)
    assert story.status is StoryStatus.REJECTED
    assert story.summary is None


def test_more_coverage_gives_a_rejected_story_a_second_look(sessions, web):
    web.publish("press", "a", "OpenAI releases new model")
    ai = FakeAI()
    ai.impact = 2
    run(sessions, web, ai)
    web.publish("lab", "b", "OpenAI releases new model")
    run(sessions, web, hours=3)
    [story] = stories(sessions)
    assert story.status is StoryStatus.READY


# ── Major developments ──────────────────────────────────────────────────────


def test_a_major_development_reopens_the_story_with_new_coverage_only(sessions, web):
    web.publish("lab", "launch", "OpenAI releases new model")
    run(sessions, web)
    [before] = stories(sessions)

    web.publish("press", "recall", "OpenAI withdraws new model", hours_ago=-23)
    ai = FakeAI()
    ai.relation = "new_development"
    stats = run(sessions, web, ai, hours=24)
    [after] = stories(sessions)
    assert stats["developments"] == 1
    assert after.revision == 2
    assert after.first_seen_at > before.first_seen_at
    assert after.ready_at > before.ready_at  # so readers' next issue includes it
    assert after.url == "https://press.test/recall"
    summarized = next(content for purpose, content in ai.seen if purpose == "summary")
    assert "withdraws" in summarized
    assert "releases" not in summarized


def test_an_article_that_waited_can_still_reopen_a_story(sessions, web):
    web.publish("lab", "launch", "OpenAI releases new model")
    run(sessions, web)
    web.publish("press", "recall", "OpenAI withdraws new model", hours_ago=-23)
    down = FakeAI()
    down.down = True
    run_without_ai(sessions, web, down, hours=24)
    ai = FakeAI()
    ai.relation = "new_development"
    run(sessions, web, ai, hours=27)
    [story] = stories(sessions)
    assert (story.revision, story.status) == (2, StoryStatus.READY)
    assert story.summary


def test_a_development_within_hours_is_the_same_news(sessions, web):
    web.publish("lab", "launch", "OpenAI releases new model")
    run(sessions, web)
    web.publish("press", "more", "OpenAI releases new model widely", hours_ago=-2)
    ai = FakeAI()
    ai.relation = "new_development"
    run(sessions, web, ai, hours=3)
    [story] = stories(sessions)
    assert story.revision == 1


# ── When things go wrong ────────────────────────────────────────────────────


def run_without_ai(sessions, web, ai, hours=0):
    try:
        run(sessions, web, ai, hours)
    except JobFailed:
        pass


def test_one_broken_source_does_not_stop_the_others(sessions, web):
    web.publish("press", "a", "OpenAI releases new model")
    web.broken = {"blog"}
    stats = run(sessions, web)
    assert (stats["sources_ok"], stats["sources_failed"]) == (2, 1)
    assert len(stories(sessions)) == 1
    with sessions() as session:
        blog = session.scalars(select(Source).where(Source.slug == "blog")).one()
        assert (blog.consecutive_failures, blog.last_error) == (1, "HTTP 404")
    web.broken = set()
    run(sessions, web, hours=3)
    with sessions() as session:
        blog = session.scalars(select(Source).where(Source.slug == "blog")).one()
        assert (blog.consecutive_failures, blog.last_error) == (0, None)


def test_most_sources_failing_is_reported(sessions, web):
    web.broken = {"blog", "press"}
    with pytest.raises(JobFailed, match="most sources"):
        run(sessions, web)
    with sessions() as session:
        assert session.scalars(select(JobRun)).one().status is JobStatus.FAILED


def test_work_waits_when_the_ai_is_down(sessions, web):
    web.publish("press", "a", "OpenAI releases new model")
    web.publish("blog", "b", "OpenAI releases new model again")
    ai = FakeAI()
    ai.down = True
    with pytest.raises(JobFailed, match="AI did no work"):
        run(sessions, web, ai)
    assert all(story.status is StoryStatus.NEW for story in stories(sessions))
    assert all(story.summary_attempts == 0 for story in stories(sessions))

    run(sessions, web, hours=3)
    [story] = stories(sessions)
    assert story.status is StoryStatus.READY
    assert story.summary


def test_one_confusing_story_does_not_block_the_others(sessions, web):
    subjects = "chips robots laws music maths health search video".split()
    for subject in subjects:
        web.publish("press", subject, f"{subject} {subject} {subject}")
    ai = FakeAI(calls=40)
    ai.poison = "maths"
    stats = run(sessions, web, ai)
    assert stats["waiting"] == 1
    assert stats["ready"] == len(subjects) - 1
    [stuck] = [story for story in stories(sessions) if story.status is StoryStatus.NEW]
    assert stuck.headline.startswith("maths")


def test_reaching_the_daily_ai_limit_is_not_a_failure(sessions, web):
    web.publish("press", "a", "OpenAI releases new model")
    with sessions() as session, session.begin():
        for _ in range(job.MAX_CALLS_PER_DAY):
            session.add(Usage(provider="groq", purpose="triage", occurred_at=NOW))
    ai = FakeAI()
    stats = run(sessions, web, ai)
    assert ai.used == []
    assert stats["waiting"] == 1


def test_an_unreadable_story_keeps_its_headline_and_is_not_tried_forever(sessions, web):
    web.publish("press", "a", "OpenAI releases new model")
    web.unreadable = {"/a"}
    for hours in (0, 3, 6):
        run(sessions, web, hours=hours)
    [story] = stories(sessions)
    assert story.status is StoryStatus.READY
    assert (story.headline, story.summary) == ("OpenAI releases new model", None)
    assert story.summary_attempts == job.MAX_SUMMARY_ATTEMPTS


def test_two_runs_never_overlap(sessions, web):
    with sessions() as session, session.begin():
        session.add(JobRun(job=job.JOB, started_at=NOW - timedelta(minutes=5)))
    with pytest.raises(AlreadyRunning):
        run(sessions, web)
    assert count(sessions, Article) == 0


def test_a_crashed_run_does_not_block_the_next_ones(sessions, web):
    with sessions() as session, session.begin():
        session.add(JobRun(job=job.JOB, started_at=NOW - timedelta(hours=3)))
    assert run(sessions, web)["sources_ok"] == 3


def test_article_text_is_deleted_after_30_days(sessions, web):
    web.publish("press", "a", "OpenAI releases new model")
    run(sessions, web)
    with sessions() as session:
        assert session.scalars(select(Article)).one().body
    run(sessions, web, hours=24 * 31)
    with sessions() as session:
        article = session.scalars(select(Article)).one()
        assert (article.body, article.embedding) == (None, None)


def test_a_new_course_is_reported_once_and_old_ones_never(sessions, web, monkeypatch):
    spec = SourceSpec("school", "School", SourceKind.LAB, 5, "https://school.test/", "catalogue")
    monkeypatch.setattr(sources, "SOURCES", [spec])
    courses = ["old"]
    page = "<a href='/{0}' data-course='{0}'><div class='coursebox-text'>The {0} one</div></a>"

    def answer(request):
        if request.url.host == "school.test":
            return httpx.Response(200, text="".join(page.format(course) for course in courses))
        return httpx.Response(200, json={"hits": []})

    monkeypatch.setattr(web, "client", lambda: httpx.Client(transport=httpx.MockTransport(answer)))
    ai = FakeAI()
    ai.news_type = "course"
    run(sessions, web, ai)
    assert stories(sessions) == []
    courses.append("new")
    # Long after the text of old articles was deleted, the old course is still known.
    run(sessions, web, ai, hours=24 * 60)
    run(sessions, web, ai, hours=24 * 120)
    assert [(s.headline, s.news_type) for s in stories(sessions)] == [
        ("Course: The new one", "course")
    ]


def test_removed_sources_are_switched_off(sessions, web, monkeypatch):
    run(sessions, web)
    monkeypatch.setattr(sources, "SOURCES", sources.SOURCES[:2])
    assert run(sessions, web, hours=3)["sources_ok"] == 2


# ── The report ──────────────────────────────────────────────────────────────


def test_the_report_cannot_be_hijacked_by_a_headline(sessions, web):
    web.publish("press", "a", "[Click](https://evil.test) &lt;b&gt;now")
    web.unreadable = {"/a"}
    web.broken = {"blog"}
    run(sessions, web)
    with sessions() as session:
        report = shelf(session, NOW + timedelta(hours=1))
    assert r"\[Click\]" in report
    assert "<b>" not in report
    assert "A Blog: HTTP 404" in report


# ── Choosing what to ask the AI ─────────────────────────────────────────────


def article(number, title, source=1, story=None, url=None) -> Item:
    return Item(
        id=number,
        source_id=source,
        source=f"Source {source}",
        url=url or f"https://s{source}.test/{number}",
        title=title,
        description="",
        embedding=fake_embed([title])[0],
        story_id=story,
    )


def test_unrelated_articles_never_reach_the_ai():
    ai = FakeAI()
    result = find_matches(
        [article(1, "apples pears plums"), article(2, "trains boats planes", 2)], [], ai
    )
    assert (result.matches, result.undecided, ai.used) == ([], [], [])


def test_the_same_link_or_headline_needs_no_ai():
    ai = FakeAI()
    old = article(1, "apples pears plums", story=7)
    shared = article(2, "something else entirely", 2, url=old.url)
    repeated = article(3, "apples pears plums", 3)
    result = find_matches([shared, repeated], [old], ai)
    assert [(match.article_id, match.matches_article_id) for match in result.matches] == [
        (2, 1),
        (3, 1),
    ]
    assert ai.used == []


def test_undecided_articles_are_reported_when_the_ai_stops():
    ai = FakeAI(calls=1)
    old = article(1, "alpha beta gamma delta", story=7)
    new = [
        article(number, f"alpha beta gamma delta x{number}", number)
        for number in range(2, grouping.ARTICLES_PER_CALL + 4)
    ]
    result = find_matches(new, [old], ai)
    assert len(result.matches) == grouping.ARTICLES_PER_CALL
    assert len(result.undecided) == 2
    assert all(match.relation is Relation.SAME_EVENT for match in result.matches)


def test_articles_that_the_ai_skips_wait_instead_of_becoming_new_stories():
    ai = FakeAI()
    ai._grouping = lambda content: {
        "verdicts": [
            {
                "article": 1,
                "candidate": 1,
                "new_event": "",
                "candidate_event": "",
                "relation": "different",
            }
        ]
    }
    old = article(1, "alpha beta gamma delta", story=7)
    new = [article(2, "alpha beta gamma delta x", 2), article(3, "alpha beta gamma delta y", 3)]
    result = find_matches(new, [old], ai)
    assert result.matches == []
    assert 3 in result.undecided
