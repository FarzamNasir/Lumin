"""Reading the places where people talk, using small samples of their real formats."""

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from lumin.newsroom import signals
from lumin.newsroom.fetchers import Request
from lumin.newsroom.signals import read_signals

NOW = datetime(2026, 12, 20, 12, tzinfo=UTC)
YESTERDAY = "Sat, 19 Dec 2026 10:00:00 GMT"


def read(reader, page, pages=None):
    """Read one place. `page` may be a function of the request, to answer by its query."""
    requests = []

    def answer(request):
        requests.append(request)
        if pages and str(request.url) in pages:
            return httpx.Response(200, text=pages[str(request.url)])
        text = page(request) if callable(page) else page
        return httpx.Response(200, text=text if isinstance(text, str) else json.dumps(text))

    client = httpx.Client(transport=httpx.MockTransport(answer))
    return *read_signals(reader, Request(client, "https://s.test/api", NOW)), requests


def test_hacker_news_gives_this_week_and_the_time_before():
    def answer(request):
        recent = "created_at_i>" + str(int((NOW - signals.WINDOW).timestamp()))
        new = recent in request.url.params["numericFilters"]
        hits = [
            {
                "title": "A looped LLM" if new else "An old LLM",
                "url": "https://a.test/x?utm_source=hn",
                "points": 90,
                "objectID": "1",
                "created_at": "2026-12-19T10:00:00Z",
            },
            {"title": "Ask HN: Which agent?", "points": 200, "objectID": "2"},
            {"title": "A new bicycle", "url": "https://a.test/bike", "points": 900},
        ]
        return {"hits": hits}

    recent, past, requests = read("hacker_news", answer)
    assert [(s.title, s.url, s.heat) for s in recent] == [
        ("Ask HN: Which agent?", "https://news.ycombinator.com/item?id=2", 200),
        ("A looped LLM", "https://a.test/x", 90),
    ]
    assert "An old LLM" in [s.title for s in past]
    # A trend that started two weeks ago must not count as normal.
    until = int((NOW - signals.GAP).timestamp())
    assert f"created_at_i<{until}" in requests[1].url.params["numericFilters"]


def test_new_projects_about_ai():
    def project(name, description, stars=900):
        return {
            "name": name,
            "description": description,
            "html_url": f"https://github.com/a/{name}",
            "stargazers_count": stars,
            "created_at": "2026-12-15T00:00:00Z",
        }

    items = [
        project("agent-box", "A sandbox"),
        project("todo", "A list"),
        project("empty", None),
        project("claude-free", "Free-API keys, jailbreak included"),
    ]
    recent, _, requests = read("github", {"items": items})
    assert [s.title for s in recent] == ["agent-box: A sandbox"]
    assert requests[0].url.params["q"] == "created:2026-11-29..2026-12-20 stars:>500"


def test_models_without_copies_and_old_favourites():
    models = [
        {"id": "maker/Loop-4B", "likes": 50, "createdAt": "2026-12-10T00:00:00.000Z"},
        {"id": "fan/Loop-4B-GGUF", "likes": 90, "createdAt": "2026-12-11T00:00:00.000Z"},
        {"id": "maker/Classic", "likes": 9000, "createdAt": "2025-01-01T00:00:00.000Z"},
    ]
    recent, past, _ = read("hf_models", models)
    assert [(s.title, s.url) for s in recent] == [
        ("Loop-4B by maker", "https://huggingface.co/maker/Loop-4B")
    ]
    assert past == []


def test_papers_that_people_vote_for():
    def paper(number, votes, published):
        details = {"id": number, "title": f"Paper {number}", "upvotes": votes, "summary": "Text"}
        return {"paper": details | {"publishedAt": published}}

    papers = [
        paper("1", 40, "2026-12-10T00:00:00.000Z"),
        paper("2", 3, "2026-12-10T00:00:00.000Z"),
        paper("3", 900, "2023-01-01T00:00:00.000Z"),
    ]
    recent, _, _ = read("hf_trending", papers)
    assert [s.url for s in recent] == ["https://arxiv.org/abs/1"]


def feed(*items):
    return f'<rss version="2.0"><channel><title>S</title>{"".join(items)}</channel></rss>'


def entry(title, link="https://s.test/issue", content="", date=YESTERDAY):
    space = "http://purl.org/rss/1.0/modules/content/"
    body = f'<c:encoded xmlns:c="{space}"><![CDATA[{content}]]></c:encoded>' if content else ""
    return f"<item><title>{title}</title><link>{link}</link><pubDate>{date}</pubDate>{body}</item>"


def test_a_newsletter_gives_what_it_linked_to():
    issue = """
    <article><a href="https://a.test/loops?utm_source=tldrai"><h3>Loops are back (7 minute read)
    </h3></a><div>Models reuse layers.</div></article>
    <article><a href="https://b.test/ad"><h3>Buy this (Sponsor)</h3></a><div>Now</div></article>
    <article><a href="https://tldr.tech/jobs"><h3>Work here</h3></a></article>"""
    recent, past, _ = read("newsletter", feed(entry("TLDR AI")), {"https://s.test/issue": issue})
    [found] = recent
    assert (found.title, found.url) == ("Loops are back", "https://a.test/loops")
    assert found.detail == "Models reuse layers."
    assert past == []


ROUNDUP = """
<h1>AI Twitter Recap</h1>
<ul><li><strong>Looped models take off</strong>: <a href="https://x.com/a/1">someone</a> says so
<ul><li><strong>Only a detail of it</strong> <a href="https://x.com/a/2">more</a></li></ul></li>
<li>No title here <a href="https://x.com/a/3">link</a></li>
<li><strong>A title without a link</strong></li></ul>
<h1>AI Reddit Recap</h1>
<p><strong>Sandboxes compared</strong> <a href="https://reddit.com/r/x/1">post</a></p>
<h1>AI Discords</h1>
<p><strong>Something private</strong> <a href="https://discord.test/1">post</a></p>"""


@pytest.mark.parametrize(
    ("reader", "expected"),
    [
        ("x_posts", [("Looped models take off", "https://x.com/a/1")]),
        ("reddit_posts", [("Sandboxes compared", "https://reddit.com/r/x/1")]),
    ],
)
def test_the_daily_roundup_is_split_by_community(reader, expected):
    page = feed(entry("[AINews] A busy day", content=ROUNDUP), entry("An essay", content=ROUNDUP))
    recent, _, _ = read(reader, page)
    assert [(s.title, s.url) for s in recent] == expected


def test_one_busy_day_cannot_hide_the_others():
    points = "".join(
        f'<p><strong>Subject number {n}</strong> <a href="https://x.com/a/{n}">a</a></p>'
        for n in range(50)
    )
    page = feed(entry("[AINews] Busy", content=f"<h1>AI Twitter Recap</h1>{points}"))
    recent, _, _ = read("x_posts", page)
    assert len(recent) == signals.POINTS_PER_ROUNDUP


def test_only_recent_talks():
    old = (NOW - signals.RECENT_TALK - timedelta(days=1)).strftime("%a, %d %b %Y %H:%M:%S GMT")
    page = feed(
        entry("Building agents", "https://youtube.com/watch?v=1"),
        entry("A clip", "https://youtube.com/shorts/2"),
        entry("Old talk", "https://youtube.com/watch?v=3", date=old),
    )
    recent, _, _ = read("talks", page)
    assert [s.title for s in recent] == ["Building agents"]


@pytest.mark.parametrize("bad", ["NSFW image agent", "Uncensored agent", "Agent casino bot"])
def test_unsuitable_posts_are_dropped_everywhere(bad):
    page = feed(
        entry(bad, "https://youtube.com/watch?v=1"), entry("Fine", "https://youtube.com/watch?v=2")
    )
    recent, _, _ = read("talks", page)
    assert [s.title for s in recent] == ["Fine"]
