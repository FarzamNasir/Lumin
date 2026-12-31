"""Finding what people in AI talk about, with fake websites and a fake AI."""

import json
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from alembic import command
from sqlalchemy import select, text, update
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
from lumin.db.runs import JobFailed
from lumin.db.session import make_engine
from lumin.llm import LLMUnavailable, UnusableAnswer
from lumin.newsroom import grouping, job, sources, trends
from lumin.newsroom.report import shelf
from lumin.newsroom.rising import NEWS, Lead, Post, find_leads, terms
from lumin.newsroom.signals import Signal
from lumin.newsroom.sources import SourceSpec
from lumin.newsroom.trends import Covered, Trend, explain, spot
from lumin.topics import TREND
from tests.conftest import alembic_config
from tests.test_newsroom import FakeAI, Web, fake_embed

NOW = datetime(2026, 12, 20, 12, tzinfo=UTC)
PAGE = "Loops let a small model reuse its layers, so it needs less memory. " * 20


def post(place, title, url="", detail="", source_id=1) -> Post:
    return Post(place, Signal(title, url or f"https://{place}.test/{title}", detail), source_id)


@pytest.fixture(autouse=True)
def small_embedding(monkeypatch):
    monkeypatch.setattr(trends, "embed", fake_embed)
    monkeypatch.setattr(grouping, "embed", fake_embed)


# ── Rising words ────────────────────────────────────────────────────────────

NORMAL = [post("GitHub", f"Agent tool number {n}", f"https://g.test/{n}") for n in range(60)]
LOOPED = [
    post("X", "Looped models are here"),
    post("Reddit", "A looped model on my laptop"),
    post("Hacker News", "Why looped models work"),
]


def words(posts, past=NORMAL, limit=10):
    return [lead.term for lead in find_leads(posts, past, limit)]


def test_a_word_that_rises_in_several_places_is_a_lead():
    chatter = [post("X", f"Agent tool {n}") for n in range(20)]
    [lead] = find_leads([*LOOPED, *chatter], NORMAL, 10)
    assert "looped" in lead.term
    assert {p.place for p in lead.posts} == {"X", "Reddit", "Hacker News"}


def test_one_community_alone_is_not_enough():
    assert words([post("X", f"Looped models, part {n}") for n in "abcdef"]) == []


def test_words_that_are_always_common_do_not_count():
    usual = [post(place, "An agent tool") for place in ("X", "Reddit", "Hacker News")]
    assert words(usual) == []


def test_news_supports_a_lead_but_never_starts_one():
    news = [post(NEWS, f"Senate passes budget {n}") for n in "abc"]
    assert words([*news, post("X", "Senate budget")]) == []
    [lead] = find_leads([*LOOPED, post(NEWS, "A lab ships a looped model")], NORMAL, 10)
    assert NEWS in {p.place for p in lead.posts}


def test_company_and_model_names_never_start_a_lead():
    names = [post(place, "Claude Opus") for place in ("X", "Reddit", "Hacker News")]
    models = [post("Hugging Face", "Zephyr by maker")]
    new_model = [post(place, "Zephyr") for place in ("X", "Reddit", "Hacker News")]
    assert words(names) == []
    assert words([*models, *new_model]) == []
    subject = [post(place, "Opus safeguards") for place in ("X", "Reddit", "Hacker News")]
    assert words(subject) != []


def test_the_same_posts_are_only_one_lead():
    same = [post(place, "Full duplex voice") for place in ("X", "Reddit", "Hacker News")]
    assert len(words(same)) == 1


def test_only_plurals_are_joined():
    assert terms("sandboxes") == terms("sandbox")
    assert terms("models") == terms("model")
    assert terms("looped") != terms("loop")
    assert "skydive" in terms("MiniSkydive")
    assert "loop agent" not in terms("loop, agent")


# ── Posts that belong together ──────────────────────────────────────────────


def focused(*posts):
    return [p.signal.title for lead in trends.focus([Lead("x", posts, 1)]) for p in lead.posts]


def test_posts_that_only_share_a_word_are_separated():
    notes = [
        post("Hacker News", "Claude crypto research notes"),
        post("TLDR AI", "Claude crypto research notes reviewed"),
        post("Reddit", "Claude crypto research notes discussed"),
    ]
    money = [
        post("GitHub", "Trading desk for tokenized stocks and crypto"),
        post(NEWS, "Hackers stole crypto from an exchange"),
    ]
    assert sorted(focused(*money, *notes)) == sorted(p.signal.title for p in notes)


def test_a_group_needs_three_posts_from_two_communities():
    """Real case: two posts and a news article about one app preview became a "trend"."""
    same = "Looped models compared"
    assert focused(post("X", same), post("Reddit", same, "https://r.test")) == []
    assert focused(*(post("X", same, f"https://x.test/{n}") for n in range(4))) == []
    assert (
        focused(*(post(NEWS, same, f"https://n.test/{n}") for n in range(4)), post("X", same)) == []
    )
    assert focused(*(post(p, same) for p in ("X", "Reddit", NEWS))) == []
    assert len(focused(*(post(p, same) for p in ("X", "Reddit", "GitHub")))) == 3


def test_other_communities_are_preferred_among_equals():
    same = "Looped models compared"
    many = [post("X", same, f"https://x.test/{n}") for n in range(8)]
    lead = Lead("x", (*many, post("Reddit", same), post("GitHub", same)), 1)
    [found] = trends.focus([lead])
    assert len(found.posts) == trends.MAX_POSTS
    assert {p.place for p in found.posts} == {"X", "Reddit", "GitHub"}


# ── Judging leads ───────────────────────────────────────────────────────────


class Judge:
    """Answers with prepared verdicts, or raises a prepared problem."""

    def __init__(self, *answers):
        self.answers, self.requests = list(answers), []
        self.calls_left = 50

    def ask(self, purpose, instructions, content, answer, max_output, **_):
        self.requests.append(content)
        prepared = self.answers.pop(0)
        if isinstance(prepared, Exception):
            raise prepared
        return answer.model_validate(prepared)


def verdict(lead, name, kind="technique"):
    return {"lead": lead, "in_common": "x", "name": name, "kind": kind}


def lead(number, *places, score=1.0):
    posts = [post(place, f"Subject {number} {place}") for place in places or ("X", "Reddit")]
    return Lead(f"word{number}", tuple(posts), score)


def test_only_real_subjects_are_kept_and_the_fastest_risers_come_first():
    kinds = ["technique", "model", "event", "broad", "repeat", "nothing", "tool"]
    leads = [lead(n, score=n) for n in range(1, len(kinds) + 1)]
    names = [f"Name{n}" for n in range(1, len(kinds) + 1)]
    verdicts = [
        verdict(n, name, kind) for n, (name, kind) in enumerate(zip(names, kinds, strict=True), 1)
    ]
    llm = Judge({"verdicts": [*verdicts, verdict(99, "Invented"), verdict(1, "")]})
    assert [trend.name for trend in spot(leads, [], llm)] == ["Name7", "Name1"]


def test_the_same_subject_is_not_found_twice():
    llm = Judge({"verdicts": [verdict(1, "Looped models"), verdict(2, "Looped models")]})
    assert len(spot([lead(1), lead(2)], [], llm)) == 1
    llm = Judge({"verdicts": [verdict(1, "Looped models")]})
    covered = [Covered("Looped models", frozenset())]
    assert spot([lead(1)], covered, llm) == []
    assert "- Looped models" in llm.requests[0]


def test_one_unusable_answer_does_not_lose_the_other_leads():
    leads = [lead(n) for n in range(trends.LEADS_PER_CALL + 1)]
    llm = Judge(UnusableAnswer("bad JSON"), {"verdicts": [verdict(1, "Loops")]})
    assert [trend.name for trend in spot(leads, [], llm)] == ["Loops"]


# ── Explaining trends ───────────────────────────────────────────────────────


def explanation(number=1, **changes):
    values = {
        "number": number,
        "posts": [{"post": 1, "about": "loops"}],
        "subject": "loops",
        "unrelated": [],
        "accuses": False,
        "is_trend": True,
        "what": "Loops let a small model reuse its layers.",
        "why_now": "People compare them now.",
        "read_first": 1,
        "topics": ["research", "invented-topic"],
        "companies": [" Acme ", ""],
        "technical": True,
    }
    return values | changes


LOOPS = Trend("Loops", tuple(LOOPED))
PAGES = [(p.signal.url, PAGE) for p in LOOPED[1:]]


def check(**changes):
    values = {
        "posts": [{"post": n, "about": "loops", "belongs": True} for n in range(1, 6)],
        "about": "one_subject",
        "claims": [{"claim": "People compare them", "proof": "compared", "holds": True}],
        "what": "Loops let a small model reuse its layers.",
        "why_now": "People compare them now.",
    }
    return values | changes


def explained(trend=LOOPS, pages=PAGES, checked=None, **changes):
    llm = Judge({"trends": [explanation(**changes)]}, checked or check())
    return explain([(trend, pages)], llm, NOW)


def stranger(*numbers):
    return [{"post": n, "about": "", "belongs": n not in numbers} for n in range(1, 6)]


def test_a_trend_is_explained():
    [(trend, _, text)] = explained()
    assert trend == LOOPS
    assert (text.topics, text.companies) == (["research"], ["Acme"])


def test_the_link_goes_to_a_page_that_can_be_read():
    urls = [p.signal.url for p in LOOPED]
    assert explained(read_first=3)[0][1] == urls[2]
    assert explained(read_first=1)[0][1] == urls[1]  # the first one couldn't be read
    assert explained(read_first=99)[0][1] == urls[1]
    assert explained(read_first=3, pages=[])[0][1] == urls[0]
    more = Trend("Loops", (*LOOPED, post("GitHub", "Loops for everyone")))
    assert explained(more, read_first=2, unrelated=[2])[0][1] == urls[2]


def test_unrelated_posts_are_removed_and_can_end_a_trend():
    more = Trend("Loops", (*LOOPED, post("GitHub", "Loops for everyone")))
    [(trend, _, _)] = explained(more, unrelated=[1])
    assert trend.places == {"Reddit", "Hacker News", "GitHub"}
    llm = Judge({"trends": [explanation(unrelated=[1, 2])]})  # so there's nothing left to check
    assert explain([(more, PAGES)], llm, NOW) == []


def test_an_accusation_needs_a_news_source():
    """Real case: Reddit and Hacker News called an app a trojan, and the AI wrote it as a fact."""
    assert explained(accuses=True) == []
    reported = Trend("Loops", (*LOOPED, post(NEWS, "Newspaper looks into loops")))
    assert len(explained(reported, accuses=True)) == 1
    assert explained(reported, accuses=True, unrelated=[4]) == []


def test_articles_are_read_before_papers_and_code(places):
    links = ["https://arxiv.org/abs/1", "https://github.com/a/b", "https://lab.test/article"]
    trend = Trend("Loops", tuple(post("X", "Loops", link) for link in links))
    pages = trends._read_pages(places.client(), trend)
    assert [url for url, _ in pages] == ["https://lab.test/article", "https://arxiv.org/abs/1"]


def test_news_does_not_count_as_a_community():
    mostly_news = Trend("Loops", (*LOOPED[:2], post(NEWS, "Loops"), post(NEWS, "More loops")))
    assert explained(mostly_news) == []


@pytest.mark.parametrize(
    "changes",
    [
        {"is_trend": False},
        {"what": ""},
        {"why_now": " "},
        {"what": "Loops made models 47 times faster."},
        {"why_now": "People at Globex compare them."},
        {"number": 7},
    ],
)
def test_weak_or_invented_explanations_are_dropped(changes):
    assert explained(**changes) == []


# ── Checking every claim ────────────────────────────────────────────────────


def test_only_what_the_posts_prove_is_kept():
    [(_, _, text)] = explained(checked=check(what="Loops reuse layers.", why_now="People compare."))
    assert (text.what, text.why_now) == ("Loops reuse layers.", "People compare.")


def test_an_unrelated_post_names_no_place_and_gets_no_link():
    """Real case: an article on dull AI writing put Hacker News under a trend about audio."""
    more = Trend("Loops", (*LOOPED, post("GitHub", "Loops for everyone")))
    [(trend, url, _)] = explained(more, checked=check(posts=stranger(2)), read_first=2)
    assert trend.places == {"X", "Hacker News", "GitHub"}
    assert url == LOOPED[2].signal.url


def test_the_checker_sees_the_text_its_posts_and_the_date():
    llm = Judge({"trends": [explanation()]}, check())
    explain([(LOOPS, PAGES)], llm, NOW)
    for expected in ("20 December 2026", "NAME: Loops", "People compare them now.", PAGE[:50]):
        assert expected in llm.requests[1]
    assert "TODAY: 20 December 2026" in llm.requests[0]


@pytest.mark.parametrize(
    "changes",
    [
        {"about": "one_announcement"},
        {"about": "several_subjects"},
        {"posts": stranger(1)},
        {"what": ""},
        {"why_now": " "},
        {"why_now": "People at Globex started using them."},
        {"claims": [], "why_now": "People compare them since 2025."},
    ],
)
def test_a_trend_that_fails_the_check_is_dropped(changes):
    assert explained(checked=check(**changes)) == []


def test_a_date_must_be_in_the_proof():
    """Real case: "how it might be used in 2027" became "launched in 2027"."""
    pages = [(LOOPED[1].signal.url, "Loops came out in March 2026. They may be big in 2027.")]

    def with_date(when, proof, holds=True):
        claims = [{"claim": "Loops came out", "proof": proof, "holds": holds}]
        text = f"Loops came out {when}."
        return explained(pages=pages, checked=check(why_now=text, claims=claims))

    assert len(with_date("in March 2026", "came out in March 2026")) == 1
    assert len(with_date("in Mar 2026", "came out in March 2026")) == 1
    assert with_date("in March 2026", "Loops came out") == []
    assert with_date("in March 2026", "came out in March 2026", holds=False) == []
    assert with_date("in 2027", "They may be big in 2027") == []


def test_may_is_a_month_only_next_to_a_number():
    assert trends._dates("It may work, says May Lee") == set()
    assert trends._dates("Out in May 2026") == {"may", "2026"}
    assert trends._dates("Out on 5 May") == {"may"}


@pytest.mark.parametrize(
    ("written", "sent"),
    [
        ("Acme shipped it, sparking interest.", "Acme shipped it."),
        ("Acme shipped it, prompting wide media coverage.", "Acme shipped it."),
        ("Acme shipped it, driving down prices.", "Acme shipped it, driving down prices."),
    ],
)
def test_empty_endings_are_cut(written, sent):
    llm = Judge({"trends": [explanation(why_now=written)]}, check())
    trend = Trend("Loops by Acme", (*LOOPED, post("GitHub", "Acme cut prices")))
    explain([(trend, PAGES)], llm, NOW)
    assert f"WHY NOW: {sent}\n" in llm.requests[1]


def test_an_unusable_check_only_costs_that_trend():
    two = {"trends": [explanation(1), explanation(2)]}
    batch = [(LOOPS, PAGES), (replace(LOOPS, name="More loops"), PAGES)]
    found = explain(batch, Judge(two, UnusableAnswer("bad JSON"), check()), NOW)
    assert [trend.name for trend, _, _ in found] == ["More loops"]


def test_an_unchecked_trend_is_never_sent():
    two = {"trends": [explanation(1), explanation(2)]}
    batch = [(LOOPS, PAGES), (replace(LOOPS, name="More loops"), PAGES)]
    found = explain(batch, Judge(two, check(), LLMUnavailable("limit")), NOW)
    assert [trend.name for trend, _, _ in found] == ["Loops"]


# ── The whole job ───────────────────────────────────────────────────────────


class TrendAI(FakeAI):
    """Finds one trend in the first lead of every request."""

    name = "Looped models"
    trend_problem = None

    def ask(self, purpose, instructions, content, answer, max_output, **_):
        if self.trend_problem and purpose.startswith("trend"):
            raise self.trend_problem
        return super().ask(purpose, instructions, content, answer, max_output)

    def __getattr__(self, name):
        if name == "_trend text":
            return self._explain
        if name == "_trend check":
            return lambda content: check()
        raise AttributeError(name)

    def _trends(self, content):
        return {"verdicts": [verdict(1, self.name)]}

    def _explain(self, content):
        return {"trends": [explanation(topics=["research"], companies=[])]}


class Places(Web):
    """The fake websites, and three places where people talk about loops."""

    def __init__(self):
        super().__init__()
        self.subject = "Looped models"
        self.silent = set()

    def _answer(self, request):
        host = request.url.host
        if host in self.silent:
            return httpx.Response(500)
        if host == "talk.test":
            link = f"https://youtube.test/{self.subject.replace(' ', '-')}"
            talks = "".join(
                f"<item><title>{self.subject} {ending}</title><link>{link}-{ending}</link>"
                "<pubDate>Sat, 19 Dec 2026 10:00:00 GMT</pubDate></item>"
                for ending in ("explained", "compared")
            )
            feed = f'<rss version="2.0"><channel>{talks}</channel></rss>'
            return httpx.Response(200, text=feed)
        if host == "git.test" and request.url.path == "/api":
            until = re.search(r"\.\.(\S+)", request.url.params["q"])[1]
            new = until >= f"{NOW:%Y-%m-%d}"
            names = [self.subject] if new else [f"Agent tool {n}" for n in range(30)]
            projects = [
                {
                    "name": name.replace(" ", "-"),
                    "description": f"{name} agent",
                    "html_url": f"https://git.test/{name.replace(' ', '-')}",
                    "stargazers_count": 900,
                    "created_at": "2026-12-19T00:00:00Z",
                }
                for name in names
            ]
            return httpx.Response(200, text=json.dumps({"items": projects}))
        if host == "models.test":
            paper = {"id": self.subject[:3], "title": f"{self.subject} work", "upvotes": 50}
            paper |= {"publishedAt": "2026-12-19T00:00:00Z", "summary": self.subject}
            other = paper | {
                "id": "other",
                "title": "Looped models of yarn for knitting by hand",
                "summary": "",
            }
            return httpx.Response(200, text=json.dumps([{"paper": paper}, {"paper": other}]))
        if host in ("youtube.test", "git.test", "arxiv.org"):
            return httpx.Response(200, text=f"<html><body><p>{PAGE}</p></body></html>")
        return super()._answer(request)


@pytest.fixture(scope="module")
def trends_engine(fresh_database):
    url = fresh_database("trends")
    command.upgrade(alembic_config(url), "head")
    engine = make_engine(url)
    yield engine
    engine.dispose()


@pytest.fixture
def sessions(trends_engine, monkeypatch):
    with trends_engine.begin() as connection:
        connection.execute(text("TRUNCATE sources, articles, stories, usage_log, job_runs CASCADE"))
    signal = SourceKind.SIGNAL
    specs = [
        SourceSpec("lab", "The Lab", SourceKind.LAB, 5, "https://lab.test/feed"),
        SourceSpec("video", "YouTube", signal, 3, "https://talk.test/feed", "talks"),
        SourceSpec("code", "GitHub", signal, 3, "https://git.test/api", "github"),
        SourceSpec("papers", "Papers", signal, 3, "https://models.test/api", "hf_trending"),
    ]
    monkeypatch.setattr(sources, "SOURCES", specs)
    return lambda: Session(trends_engine, expire_on_commit=False)


@pytest.fixture
def places():
    web = Places()
    web.publish("lab", "a", "OpenAI releases a new model")
    return web


def run(sessions, web, ai=None, hours=0):
    return job.run(sessions, ai or TrendAI(), client=web.client(), now=NOW + timedelta(hours=hours))


def found(sessions) -> list[Story]:
    with sessions() as session:
        return list(session.scalars(select(Story).where(Story.news_type == TREND)))


def test_a_trend_goes_from_the_places_to_the_shelf(sessions, places):
    stats = run(sessions, places)
    assert (stats["trends"], stats["quiet_places"], stats["sources_ok"]) == (1, 0, 1)
    [trend] = found(sessions)
    assert trend.headline == "Looped models"
    assert trend.why_it_matters == "People compare them now."
    assert (trend.status, trend.impact) == (StoryStatus.READY, None)
    assert trend.importance == 59  # three communities, one of them with two posts
    assert trend.embedding is not None
    with sessions() as session:
        rows = session.execute(
            select(Source.name, Article.embedding).join(Article).where(Article.story_id == trend.id)
        ).all()
        assert {name for name, _ in rows} == {"GitHub", "Papers", "YouTube"}
        assert all(embedding is None for _, embedding in rows)
        assert "Trending in AI" in shelf(session, NOW)


def test_the_ai_only_sees_posts_that_belong_together(sessions, places):
    ai = TrendAI()
    run(sessions, places, ai)
    [request] = [content for purpose, content in ai.seen if purpose == "trends"]
    assert "Looped models explained" in request
    assert "knitting" not in request


def test_posts_are_never_read_as_news(sessions, places):
    run(sessions, places)
    with sessions() as session:
        news = session.scalars(select(Story).where(Story.news_type != TREND)).all()
    assert [story.headline for story in news] == ["OpenAI released a new model"]


def test_trends_are_looked_for_once_a_day_and_never_repeated(sessions, places):
    def looked(hours):
        ai = TrendAI()
        ai.name = places.subject
        run(sessions, places, ai, hours)
        with sessions() as session, session.begin():  # the database uses the real time
            fresh = Usage.occurred_at > NOW + timedelta(days=5)
            then = NOW + timedelta(hours=hours)
            session.execute(update(Usage).where(fresh).values(occurred_at=then))
        return "trends" in [purpose for purpose, _ in ai.seen]

    assert looked(hours=0)
    places.subject = "Voice sandboxes"
    assert not looked(hours=3)
    assert looked(hours=24)
    assert not looked(hours=48)  # nothing new, so the AI isn't asked
    assert [trend.headline for trend in found(sessions)] == ["Looped models", "Voice sandboxes"]


def test_the_same_posts_under_another_name_are_the_same_trend(sessions, places, monkeypatch):
    def explain_all(batch, llm, now):
        return [(t, "https://x.test", trends._Explanation(**explanation())) for t, _ in batch]

    monkeypatch.setattr(trends, "explain", explain_all)
    with sessions() as session, session.begin():
        sources.sync_sources(session)
        source = session.scalar(select(Source.id))
    first, second = (
        Trend(name, tuple(post("X", f"p{n}", source_id=source) for n in range(3)))
        for name in ("Loops", "Models with loops")
    )
    links = frozenset(p.signal.url for p in first.posts)

    def write(some, covered):
        return trends._write(sessions, some, covered, Judge(), places.client(), NOW)

    assert write([first], [Covered("Earlier", links)]) == 0
    assert write([first, second], []) == 1


def test_a_silent_place_is_noted_and_does_not_stop_the_others(sessions, places, monkeypatch):
    monkeypatch.setattr("lumin.newsroom.web.time.sleep", lambda _: None)
    places.silent.add("models.test")
    stats = run(sessions, places)
    assert (stats["trends"], stats["quiet_places"], stats["sources_failed"]) == (1, 1, 0)
    with sessions() as session:
        papers = session.scalar(select(Source).where(Source.slug == "papers"))
    assert (papers.consecutive_failures, papers.last_error) == (1, "HTTP 500")


@pytest.mark.parametrize("problem", [LLMUnavailable("down"), UnusableAnswer("bad JSON")])
def test_the_ai_failing_at_trends_is_not_an_emergency(sessions, places, problem):
    ai = TrendAI()
    ai.trend_problem = problem
    assert run(sessions, places, ai)["trends"] == 0


def test_a_bug_in_trends_is_reported_but_never_stops_the_news(sessions, places, monkeypatch):
    def broken(*_):
        raise KeyError("oops")

    monkeypatch.setattr(trends, "find_leads", broken)
    with pytest.raises(JobFailed, match="looking for trends failed"):
        run(sessions, places)
    with sessions() as session:
        [story] = session.scalars(select(Story)).all()
        [last] = session.scalars(select(JobRun)).all()
    assert (story.status, story.embedding is not None) == (StoryStatus.READY, True)
    assert last.status is JobStatus.FAILED


def test_news_comes_first_when_few_ai_calls_are_left(sessions, places):
    ai = TrendAI(calls=2 + trends.CALLS_NEEDED - 1)  # judging and one summary take two
    assert run(sessions, places, ai)["trends"] == 0
    assert "trends" not in [purpose for purpose, _ in ai.seen]


def test_trends_found_before_the_ai_stopped_are_kept(sessions, places, monkeypatch):
    answers = [LLMUnavailable("limit"), UnusableAnswer("bad JSON"), "a trend"]

    def explain_some(batch, llm, now):
        answer = answers.pop()
        if isinstance(answer, Exception):
            raise answer
        return [(batch[0][0], "https://x.test", trends._Explanation(**explanation()))]

    monkeypatch.setattr(trends, "explain", explain_some)
    with sessions() as session, session.begin():
        sources.sync_sources(session)
        source = session.scalar(select(Source.id))
    many = [Trend(f"T{n}", (post("X", f"a{n}", source_id=source),)) for n in range(9)]
    assert trends._write(sessions, many, [], Judge(), places.client(), NOW) == 1
    assert answers == []


def test_checking_stops_when_enough_trends_are_found(sessions, places, monkeypatch):
    batches = []

    def explain_all(batch, llm, now):
        batches.append(len(batch))
        return [(t, "https://x.test", trends._Explanation(**explanation())) for t, _ in batch]

    monkeypatch.setattr(trends, "explain", explain_all)
    with sessions() as session, session.begin():
        sources.sync_sources(session)
        source = session.scalar(select(Source.id))
    many = [Trend(f"T{n}", (post("X", f"a{n}", source_id=source),)) for n in range(9)]
    saved = trends._write(sessions, many, [], Judge(), places.client(), NOW)
    assert (saved, batches) == (4, [2, 2])
