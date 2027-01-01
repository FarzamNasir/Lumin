"""What people in AI are talking about, read from places where they talk.

These posts are never news by themselves. `trends` uses them to find subjects that come up in
several separate communities.
"""

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

import httpx
from lxml import html as lxml_html

from lumin.links import is_web_link
from lumin.newsroom.fetchers import Request, entry_date, parse_date, parse_feed
from lumin.newsroom.web import clean_url, fetch

WINDOW = timedelta(days=7)
# New projects and models can stay popular for longer than a news story.
NEW_PROJECT = timedelta(days=21)
NEW_MODEL = timedelta(days=45)
RECENT_TALK = timedelta(days=14)
# What is normal, to compare this week with. The gap keeps a trend that started two weeks
# ago from counting as normal.
PAST = timedelta(days=63)
GAP = timedelta(days=21)

MIN_POINTS = 60
MIN_STARS = 500
MIN_PAPER_VOTES = 15
POINTS_PER_ROUNDUP = 20  # so one busy day doesn't hide the others

MAX_PER_PLACE = 80
TITLE_CHARS = 120
DETAIL_CHARS = 700

# Hacker News and GitHub cover all of technology. This only removes the obvious rest.
ABOUT_AI = re.compile(
    r"\b(a\.?i\.?|llms?|gpt|claude|gemini|anthropic|openai|mistral|deepseek|qwen|llama|grok|"
    r"agents?|agentic|transformers?|neural|diffusion|inference|prompt(s|ing)?|vibe.?cod\w+|"
    r"machine learning|embeddings?|rag|mcp|fine.?tun\w+|language models?|copilot|codex|skills|"
    r"hugging ?face|harness(es)?|chatbots?)\b",
    re.IGNORECASE,
)
# Copies of a popular model in other formats would crowd out everything else.
MODEL_COPY = re.compile(r"gguf|gptq|awq|mlx|quant|uncensored|abliterated|\bfp8\b", re.IGNORECASE)
# Popular lists contain these too, and they must never reach a reader.
UNSUITABLE = re.compile(
    r"nsfw|uncensored|girlfriend|\bnudes?\b|undress|\bporn\w*|\bsex\w*|hentai|abliterated|"
    r"jailbreak|cracked|free.?api|casino|betting",
    re.IGNORECASE,
)
READING_TIME = re.compile(r"\s*\((?:\d+ minute read|GitHub Repo|Website|Tool)\)$", re.IGNORECASE)


@dataclass(frozen=True)
class Signal:
    """One post, project or paper that people are paying attention to."""

    title: str
    url: str
    detail: str = ""
    heat: int | None = None  # points, stars or votes, which only compare within one place
    published_at: datetime | None = None


@dataclass(frozen=True)
class Period:
    since: datetime
    until: datetime

    def covers(self, moment: datetime | None) -> bool:
        return moment is not None and self.since <= moment <= self.until


def hacker_news(request: Request, period: Period) -> list[Signal]:
    since, until = int(period.since.timestamp()), int(period.until.timestamp())
    query = httpx.QueryParams(
        tags="story",
        numericFilters=f"created_at_i>{since},created_at_i<{until},points>{MIN_POINTS}",
        hitsPerPage=1000,
    )
    hits = json.loads(fetch(request.client, f"{request.url}?{query}"))["hits"]
    return [
        Signal(
            title=hit["title"],
            url=hit.get("url") or f"https://news.ycombinator.com/item?id={hit['objectID']}",
            heat=hit["points"],
            published_at=parse_date(hit.get("created_at", "")),
        )
        for hit in sorted(hits, key=lambda hit: -hit["points"])
        if ABOUT_AI.search(hit["title"])
    ]


def github_projects(request: Request, period: Period) -> list[Signal]:
    """New projects that gained stars unusually fast."""
    since = min(period.since, period.until - NEW_PROJECT).date()
    query = httpx.QueryParams(
        q=f"created:{since}..{period.until.date()} stars:>{MIN_STARS}",
        sort="stars",
        order="desc",
        per_page=100,
    )
    projects = json.loads(fetch(request.client, f"{request.url}?{query}"))["items"]
    return [
        Signal(
            title=f"{project['name']}: {project['description']}",
            url=project["html_url"],
            detail=project["description"],
            heat=project["stargazers_count"],
            published_at=parse_date(project["created_at"]),
        )
        for project in projects
        if project["description"]
        and ABOUT_AI.search(f"{project['name'].replace('-', ' ')} {project['description']}")
    ]


def hugging_face_models(request: Request, period: Period) -> list[Signal]:
    found = []
    for model in json.loads(fetch(request.client, request.url)):
        created = parse_date(model.get("createdAt", ""))
        if created and created < request.now - NEW_MODEL or MODEL_COPY.search(model["id"]):
            continue
        maker, _, name = model["id"].rpartition("/")
        found.append(
            Signal(
                title=f"{name} by {maker}",
                url=f"https://huggingface.co/{model['id']}",
                heat=model.get("likes"),
                published_at=created,
            )
        )
    return found


def hugging_face_papers(request: Request, period: Period) -> list[Signal]:
    found = []
    for item in json.loads(fetch(request.client, request.url)):
        paper = item["paper"]
        published = parse_date(paper.get("publishedAt", ""))
        # Famous old papers are on this list too.
        if published is None or published < request.now - NEW_MODEL:
            continue
        if paper.get("upvotes", 0) >= MIN_PAPER_VOTES:
            found.append(
                Signal(
                    title=paper["title"],
                    url=f"https://arxiv.org/abs/{paper['id']}",
                    detail=paper.get("summary") or "",
                    heat=paper["upvotes"],
                    published_at=published,
                )
            )
    return found


def newsletter(request: Request, period: Period) -> list[Signal]:
    """TLDR AI's feed holds only titles, so read what each issue linked to."""
    found = []
    for entry in parse_feed(request).entries:
        published = entry_date(entry)
        if not period.covers(published):
            continue
        page = lxml_html.fromstring(fetch(request.client, entry.link))
        for article in page.iter("article"):
            for link in article.xpath(".//a[.//h3]"):
                title, url = _text(link), link.get("href", "")
                if "(sponsor)" in title.lower() or "tldr.tech" in url:
                    continue
                detail = _text(article).removeprefix(title)
                found.append(Signal(READING_TIME.sub("", title), url, detail, None, published))
    return found


def x_posts(request: Request, period: Period) -> list[Signal]:
    return _roundup(request, period, "ai twitter recap")


def reddit_posts(request: Request, period: Period) -> list[Signal]:
    return _roundup(request, period, "ai reddit recap")


def _roundup(request: Request, period: Period, part: str) -> list[Signal]:
    """X and Reddit don't allow free automated reading. AINews reads both and publishes a
    daily roundup, in which every point starts with a title in bold."""
    found = []
    for entry in parse_feed(request).entries:
        published = entry_date(entry)
        is_roundup = entry.title.startswith("[AINews]") and entry.get("content")
        if not is_roundup or not period.covers(published):
            continue
        inside, points = False, []
        for block in lxml_html.fromstring(f"<div>{entry.content[0].value}</div>").iter(
            "h1", "h2", "p", "li"
        ):
            text = _text(block)
            if block.tag == "h1":
                inside = text.lower() == part
            # A point inside another point only adds detail to it.
            elif inside and block.tag in ("p", "li") and not block.xpath("ancestor::li"):
                links = block.xpath(".//a/@href")
                if links and (title := _bold_start(block, text)):
                    points.append(Signal(title, links[0], text[len(title) :], None, published))
        found += points[:POINTS_PER_ROUNDUP]
    return found


def talks(request: Request, period: Period) -> list[Signal]:
    return [
        Signal(entry.title, entry.link, entry.get("summary", ""), None, published)
        for entry in parse_feed(request).entries
        if "/shorts/" not in entry.link
        and (published := entry_date(entry))
        and published >= request.now - RECENT_TALK
    ]


READERS: dict[str, Callable[[Request, Period], list[Signal]]] = {
    "hacker_news": hacker_news,
    "github": github_projects,
    "hf_models": hugging_face_models,
    "hf_trending": hugging_face_papers,
    "newsletter": newsletter,
    "x_posts": x_posts,
    "reddit_posts": reddit_posts,
    "talks": talks,
}


# The places that can also be read as they were weeks ago.
HAVE_A_PAST = {"hacker_news", "github", "newsletter"}


def read_signals(reader: str, request: Request) -> tuple[list[Signal], list[Signal]]:
    """This week's posts from one place, and older ones to compare them with."""
    now = request.now
    recent = _read(reader, request, Period(now - WINDOW, now))
    if reader not in HAVE_A_PAST:
        return recent[:MAX_PER_PLACE], []
    return recent[:MAX_PER_PLACE], _read(reader, request, Period(now - PAST, now - GAP))


def _read(reader: str, request: Request, period: Period) -> list[Signal]:
    """Best or newest first, each link once."""
    unique: dict[str, Signal] = {}
    for signal in map(_tidy, READERS[reader](request, period)):
        suitable = not UNSUITABLE.search(f"{signal.title} {signal.detail} {signal.url}")
        if signal.title and suitable and is_web_link(signal.url):
            unique.setdefault(signal.url, signal)
    return list(unique.values())


def _tidy(signal: Signal) -> Signal:
    return Signal(
        title=_shorten(signal.title, TITLE_CHARS),
        url=clean_url(signal.url),
        detail=_shorten(signal.detail.lstrip(" :.-–—"), DETAIL_CHARS),
        heat=signal.heat,
        published_at=signal.published_at,
    )


def _shorten(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0]


def _text(element: lxml_html.HtmlElement) -> str:
    return " ".join(element.text_content().split())


def _bold_start(block: lxml_html.HtmlElement, text: str) -> str:
    """The title of a point, which is the bold text that it opens with."""
    first = next(block.iter("strong", "b"), None)
    title = _text(first).rstrip(":") if first is not None else ""
    return title if len(title) >= 8 and text.startswith(title) else ""
