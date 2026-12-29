"""One function per kind of source. Each returns the articles it finds."""

import json
import logging
import re
from calendar import timegm
from collections.abc import Callable, Container
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import urljoin

import feedparser
import httpx
import trafilatura
from lxml import etree
from lxml import html as lxml_html

from lumin.logs import safe_error
from lumin.newsroom.web import (
    MIN_ARTICLE_CHARS,
    article_text,
    clean_url,
    fetch,
    html_to_text,
    is_web_link,
)

log = logging.getLogger(__name__)

# Feeds hold years of history. Anything older than this isn't news.
MAX_AGE = timedelta(days=4)

# A paper needs this many Hugging Face votes. About 50 are listed each day.
MIN_PAPER_VOTES = 40

# Short clips and daily roundups repeat news that Lumin already has.
UNWANTED_LINK = re.compile(r"youtube\.com/shorts/")
UNWANTED_TITLE = re.compile(r"^\[AINews\]")

# Anthropic puts model launches at the top level, such as /claude-opus-5-6-and-sonnet-5-6.
ARTICLE_LINK = re.compile(r"/(news|research|engineering)/[^/]+$|\.com/claude-[^/]*\d[^/]*$")

MAX_SITEMAP_PAGES = 12
DESCRIPTION_CHARS = 600
BODY_CHARS = 20_000


@dataclass(frozen=True)
class Found:
    """An article as a source describes it."""

    url: str
    title: str
    description: str = ""
    body: str | None = None
    published_at: datetime | None = None
    votes: int | None = None
    is_new: bool = True  # False for something to remember, but not to report


@dataclass(frozen=True)
class Request:
    client: httpx.Client
    url: str
    now: datetime
    known: Container[str] = frozenset()  # links this source already gave us


def rss(request: Request) -> list[Found]:
    feed = parse_feed(request)
    found = []
    for entry in feed.entries:
        full = html_to_text(entry.content[0].value) if entry.get("content") else ""
        found.append(
            Found(
                url=clean_url(entry.get("link", "")),
                title=html_to_text(entry.get("title", "")),
                description=html_to_text(entry.get("summary", ""))[:DESCRIPTION_CHARS],
                body=full[:BODY_CHARS] if len(full) >= MIN_ARTICLE_CHARS else None,
                published_at=entry_date(entry),
            )
        )
    return found


def techmeme(request: Request) -> list[Found]:
    """Techmeme links to itself, so take the original article from the description."""
    found = []
    for entry in parse_feed(request).entries:
        summary = entry.get("summary", "")
        if not summary:
            continue
        # Other links in the description lead to the outlet's home page or the author.
        original = lxml_html.fromstring(f"<div>{summary}</div>").xpath("string(//b//a/@href)")
        title = html_to_text(entry.get("title", ""))
        found.append(
            Found(
                url=clean_url(original),
                title=re.sub(r"\s*\([^()]*\)$", "", title),  # drop "(Author/Outlet)"
                description=html_to_text(summary)[:DESCRIPTION_CHARS],
                published_at=entry_date(entry),
            )
        )
    return found


def sitemap(request: Request) -> list[Found]:
    """For sites with no feed. Lists changed pages, then reads each new one for its real date."""
    # Entities are switched off so a hostile file can't use them.
    parser = etree.XMLParser(resolve_entities=False, no_network=True)
    root = etree.fromstring(fetch(request.client, request.url), parser)
    changed = []
    for page in root.iterfind("{*}url"):
        link = clean_url(page.findtext("{*}loc", ""))
        modified = parse_date(page.findtext("{*}lastmod", ""))
        is_article = ARTICLE_LINK.search(link)
        is_new = modified and modified >= request.now - MAX_AGE and link not in request.known
        if is_article and is_new:
            changed.append((modified, link))

    found = []
    for modified, link in sorted(changed, reverse=True)[:MAX_SITEMAP_PAGES]:
        try:
            page = fetch(request.client, link)
        except (httpx.HTTPError, ValueError) as problem:
            # One broken page must not hide the others.
            log.warning("Skipped one page of a sitemap (%s)", safe_error(problem))
            continue
        details = trafilatura.extract_metadata(page)
        if details is None or not details.title:
            continue
        # Old pages are edited too. The printed date shows whether this is new.
        exact = re.search(rb'article:published_time" content="([^"]+)"', page)
        published = parse_date(exact[1].decode() if exact else details.date or "")
        found.append(
            Found(
                url=link,
                title=html_to_text(details.title),
                description=html_to_text(details.description or "")[:DESCRIPTION_CHARS],
                body=(article_text(page) or "")[:BODY_CHARS] or None,
                published_at=published or modified,
            )
        )
    return found


def hf_papers(request: Request) -> list[Found]:
    found = []
    for item in json.loads(fetch(request.client, request.url)):
        paper = item["paper"]
        votes = paper.get("upvotes", 0)
        if votes < MIN_PAPER_VOTES:
            continue
        abstract = " ".join((paper.get("summary") or "").split())
        organization = (item.get("organization") or paper.get("organization") or {}).get("fullname")
        credit = f"A paper from {organization}. " if organization else ""
        found.append(
            Found(
                url=f"https://arxiv.org/abs/{paper['id']}",
                title=" ".join(paper["title"].split()),
                description=abstract[:DESCRIPTION_CHARS],
                body=credit + abstract if abstract else None,
                published_at=parse_date(paper.get("submittedOnDailyAt") or paper["publishedAt"]),
                votes=votes,
            )
        )
    return found


def catalogue(request: Request) -> list[Found]:
    """A list of courses without dates. One counts as new if it wasn't there before.

    So the first visit only remembers which courses exist.
    """
    page = lxml_html.fromstring(fetch(request.client, request.url))
    found = []
    for course in page.xpath("//a[@data-course]"):
        title, about = (
            " ".join(course.xpath(f"string(.//*[@class='{name}'])").split())
            for name in ("coursebox-text", "coursebox-text-description")
        )
        found.append(
            Found(
                url=clean_url(urljoin(request.url, course.get("href", ""))),
                title=f"Course: {title}" if title else "",
                description=about[:DESCRIPTION_CHARS],
                published_at=request.now,
                is_new=bool(request.known),
            )
        )
    if not found:
        raise ValueError("Catalogue has no courses")
    return found


FETCHERS: dict[str, Callable[[Request], list[Found]]] = {
    "rss": rss,
    "techmeme": techmeme,
    "sitemap": sitemap,
    "hf_papers": hf_papers,
    "catalogue": catalogue,
}


def find_articles(fetcher: str, request: Request) -> list[Found]:
    """Run a fetcher and keep only usable, recent articles.

    Undated articles are skipped, because they could be years old.
    """
    kept: dict[str, Found] = {}
    for item in FETCHERS[fetcher](request):
        if not item.title or not is_web_link(item.url):
            continue
        if UNWANTED_LINK.search(item.url) or UNWANTED_TITLE.search(item.title):
            continue
        if item.published_at is None or item.published_at < request.now - MAX_AGE:
            continue
        kept.setdefault(item.url, item)
    return list(kept.values())


def hacker_news_votes(client: httpx.Client, now: datetime) -> dict[str, int]:
    """Points for links shared on Hacker News in the last few days."""
    since = int((now - MAX_AGE).timestamp())
    response = client.get(
        "https://hn.algolia.com/api/v1/search",
        params={
            "tags": "story",
            "numericFilters": f"created_at_i>{since},points>50",
            "hitsPerPage": 1000,
        },
    )
    response.raise_for_status()
    votes: dict[str, int] = {}
    for hit in response.json()["hits"]:
        if hit.get("url"):
            link = clean_url(hit["url"])
            votes[link] = max(votes.get(link, 0), hit["points"])
    return votes


def parse_feed(request: Request) -> feedparser.FeedParserDict:
    feed = feedparser.parse(fetch(request.client, request.url))
    if not feed.entries:
        # A blocked page often answers normally but contains no articles.
        raise ValueError("Feed has no entries")
    return feed


def entry_date(entry: feedparser.FeedParserDict) -> datetime | None:
    parsed = entry.get("published_parsed") or entry.get("updated_parsed")
    return datetime.fromtimestamp(timegm(parsed), UTC) if parsed else None


def parse_date(value: str) -> datetime | None:
    try:
        moment = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)
