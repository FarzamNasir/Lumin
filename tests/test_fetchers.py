"""Reading sources, using small samples of their real formats."""

import json
from datetime import UTC, datetime

import httpx
import pytest

from lumin.newsroom import web
from lumin.newsroom.fetchers import Request, find_articles, hacker_news_votes
from lumin.newsroom.web import article_text, clean_url, fetch, html_to_text

NOW = datetime(2026, 12, 20, 12, tzinfo=UTC)
LONG_TEXT = "The model was released today and it is available to everyone. " * 20


def client_for(pages: dict[str, str | int]) -> httpx.Client:
    """A client that serves these pages. A number means an error with that status."""

    def answer(request: httpx.Request) -> httpx.Response:
        page = pages.get(str(request.url), 404)
        return httpx.Response(page) if isinstance(page, int) else httpx.Response(200, text=page)

    return httpx.Client(transport=httpx.MockTransport(answer))


def read(fetcher: str, page: str, known=frozenset(), **pages):
    client = client_for({"https://s.test/feed": page} | pages.get("pages", {}))
    return find_articles(fetcher, Request(client, "https://s.test/feed", NOW, known))


def feed(*items: str) -> str:
    return f'<rss version="2.0"><channel><title>S</title>{"".join(items)}</channel></rss>'


def item(title="A title", link="https://s.test/a", date="Sat, 19 Dec 2026 10:00:00 GMT", more=""):
    published = f"<pubDate>{date}</pubDate>" if date else ""
    return f"<item><title>{title}</title><link>{link}</link>{published}{more}</item>"


# ── Feeds ───────────────────────────────────────────────────────────────────


def test_feed_articles_are_cleaned():
    more = "<description>&lt;p&gt;Some &lt;b&gt;bold&lt;/b&gt; text&lt;/p&gt;</description>"
    page = feed(item("Q&amp;amp;A", "https://s.test/a?utm_source=rss", more=more))
    [found] = read("rss", page)
    assert found.url == "https://s.test/a"
    assert found.title == "Q&A"
    assert found.description == "Some bold text"
    assert found.published_at == datetime(2026, 12, 19, 10, tzinfo=UTC)


@pytest.mark.parametrize(
    "unwanted",
    [
        item(date="Mon, 14 Dec 2026 10:00:00 GMT"),  # too old
        item(date=""),  # could be years old
        item(title=""),
        item(link="javascript:alert(1)"),
        item(link="https://www.youtube.com/shorts/abc"),
        item(title="[AINews] not much happened today"),
    ],
)
def test_unwanted_articles_are_skipped(unwanted):
    found = read("rss", feed(unwanted, item(link="https://s.test/good")))
    assert [article.url for article in found] == ["https://s.test/good"]


def test_an_empty_feed_counts_as_a_failure():
    with pytest.raises(ValueError, match="no entries"):
        read("rss", "<html>Please verify you are human</html>")


def test_techmeme_gives_the_original_article():
    html = (
        '<a href="https://news.test/story"><img src="i.jpg"></a>'
        '<a href="https://www.techmeme.com/1#a">link</a> Ann / <a href="https://x.com/ann">@ann</a>'
        '<b><a href="https://news.test/story">Big headline</a></b> More text'
    ).replace("<", "&lt;")
    more = f"<description>{html}</description>"
    page = feed(item("Big headline (Ann/News)", "https://www.techmeme.com/1#a", more=more))
    [found] = read("techmeme", page)
    assert found.url == "https://news.test/story"
    assert found.title == "Big headline"


# ── Other formats ───────────────────────────────────────────────────────────


def sitemap(*pages: tuple[str, str]) -> str:
    rows = "".join(f"<url><loc>{u}</loc><lastmod>{d}</lastmod></url>" for u, d in pages)
    return f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{rows}</urlset>'


def article_page(title: str, published: str) -> str:
    return (
        f'<html><head><title>{title}</title><meta property="og:title" content="{title}">'
        f'<meta property="article:published_time" content="{published}"></head>'
        f"<body><article><p>{LONG_TEXT}</p></article></body></html>"
    )


def test_sitemap_uses_the_printed_date_and_survives_broken_pages():
    changed = "2026-12-20T09:00:00Z"
    page = sitemap(
        ("https://lab.test/news/new", changed),
        ("https://lab.test/news/old-but-edited", changed),
        ("https://lab.test/news/broken", changed),
        ("https://lab.test/news/known", changed),
        ("https://lab.test/careers", changed),
    )
    pages = {
        "https://lab.test/news/new": article_page("New model", "2026-12-20T08:00:00Z"),
        "https://lab.test/news/old-but-edited": article_page("Old", "2024-03-04T08:00:00Z"),
        "https://lab.test/news/broken": 404,
        "https://lab.test/news/known": article_page("Known", "2026-12-20T08:00:00Z"),
    }
    [found] = read("sitemap", page, known={"https://lab.test/news/known"}, pages=pages)
    assert found.title == "New model"
    assert found.published_at == datetime(2026, 12, 20, 8, tzinfo=UTC)
    assert "available to everyone" in found.body


def test_sitemap_finds_model_launches_outside_the_news_section():
    link = "https://lab.com/claude-opus-9-and-sonnet-9"
    page = sitemap((link, "2026-12-20T09:00:00Z"), ("https://lab.com/claude", "2026-12-20"))
    launch = article_page("Introducing Claude Opus 9", "").replace(
        "</head>", '<meta name="date" content="2026-12-19"></head>'
    )
    [found] = read("sitemap", page, pages={link: launch})
    assert found.title == "Introducing Claude Opus 9"
    assert found.published_at == datetime(2026, 12, 19, tzinfo=UTC)


def test_only_popular_papers_are_kept():
    def paper(number, votes):
        return {
            "paper": {
                "id": number,
                "title": f"Paper\n {number}",
                "summary": "We show  that",
                "upvotes": votes,
                "publishedAt": "2026-12-18T00:00:00.000Z",
                "submittedOnDailyAt": "2026-12-19T00:00:00.000Z",
            }
        }

    popular = paper("2612.1", 200) | {"organization": {"fullname": "Acme Lab"}}
    [found] = read("hf_papers", json.dumps([popular, paper("2612.2", 3)]))
    assert found.body == "A paper from Acme Lab. We show that"
    assert found.description == "We show that"
    assert found.url == "https://arxiv.org/abs/2612.1"
    assert found.title == "Paper 2612.1"
    assert found.votes == 200


def test_hacker_news_votes_use_the_highest_count():
    hits = [
        {"url": "https://s.test/a?utm_source=hn", "points": 80},
        {"url": "https://s.test/a", "points": 300},
        {"url": None, "points": 500},
    ]
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"hits": hits}))
    assert hacker_news_votes(httpx.Client(transport=transport), NOW) == {"https://s.test/a": 300}


# ── Web helpers ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("raw", "clean"),
    [
        ("HTTPS://Example.com/Path?utm_medium=x&id=5#top", "https://example.com/Path?id=5"),
        (" https://a.test/?ref=home ", "https://a.test/"),
        ("https://a.test/watch?v=abc&fbclid=1", "https://a.test/watch?v=abc"),
    ],
)
def test_clean_url(raw, clean):
    assert clean_url(raw) == clean


def test_fetch_retries_problems_that_pass(monkeypatch):
    monkeypatch.setattr(web.time, "sleep", lambda seconds: None)
    replies = [httpx.Response(503), httpx.ConnectError("down"), httpx.Response(200, text="ok")]

    def answer(request):
        result = replies.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    assert fetch(httpx.Client(transport=httpx.MockTransport(answer)), "https://s.test") == b"ok"


def test_fetch_gives_up_on_missing_and_huge_pages(monkeypatch):
    with pytest.raises(httpx.HTTPStatusError):
        fetch(client_for({}), "https://s.test/missing")
    monkeypatch.setattr(web, "MAX_PAGE_BYTES", 10)
    with pytest.raises(ValueError, match="too large"):
        fetch(client_for({"https://s.test/big": "x" * 100}), "https://s.test/big")


def test_short_pages_are_not_articles():
    assert article_text(b"<html><body><p>Subscribe to read this.</p></body></html>") is None
    assert "available" in article_text(article_page("T", "2026-12-20").encode())


def test_html_to_text_handles_empty_and_broken_input():
    assert html_to_text("  ") == ""
    assert html_to_text("<!-- only a comment -->") == ""
    assert html_to_text("a <b>b") == "a b"


# ── Course catalogues ───────────────────────────────────────────────────────


def course(slug, title, about="Learn it."):
    return (
        f'<a href="/{slug}" class="coursebox-container" data-course="{slug}">'
        f'<div class="coursebox-text" role="heading">\n {title}\n</div>'
        f'<div class="coursebox-text-description">{about}</div></a>'
    )


def test_the_first_visit_to_a_catalogue_only_remembers_the_courses():
    page = f"<html><a href='/login'>Sign in</a>{course('agents', 'Agents 101')}</html>"
    [found] = read("catalogue", page)
    assert (found.title, found.url) == ("Course: Agents 101", "https://s.test/agents")
    assert (found.description, found.published_at, found.is_new) == ("Learn it.", NOW, False)
    [again] = read("catalogue", page, known={"https://s.test/other"})
    assert again.is_new


def test_an_empty_catalogue_counts_as_a_failure():
    with pytest.raises(ValueError, match="no courses"):
        read("catalogue", "<html><p>We are redesigning our site</p></html>")
