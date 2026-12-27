"""Fetching pages politely and turning them into plain text."""

import time
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx
import trafilatura
from lxml import html as lxml_html

USER_AGENT = "Mozilla/5.0 (compatible; NewsReader/1.0)"
MAX_PAGE_BYTES = 6_000_000
RETRY_STATUSES = {408, 425, 429, 500, 502, 503, 504, 520, 522, 524}

# Shorter than this is usually a paywall, a cookie notice or a blocked page.
MIN_ARTICLE_CHARS = 700


def new_client() -> httpx.Client:
    return httpx.Client(
        headers={"User-Agent": USER_AGENT, "Accept-Language": "en"},
        timeout=httpx.Timeout(20, connect=10),
        follow_redirects=True,
    )


def fetch(client: httpx.Client, url: str, attempts: int = 3) -> bytes:
    """Download a page, retrying problems that tend to pass."""
    for attempt in range(1, attempts + 1):
        try:
            with client.stream("GET", url) as response:
                response.raise_for_status()
                content = bytearray()
                for chunk in response.iter_bytes():
                    content += chunk
                    if len(content) > MAX_PAGE_BYTES:
                        raise ValueError("Page is too large")
                return bytes(content)
        except httpx.HTTPStatusError as error:
            if error.response.status_code not in RETRY_STATUSES or attempt == attempts:
                raise
        except httpx.TransportError:
            if attempt == attempts:
                raise
        time.sleep(2 ** (attempt - 1))
    raise AssertionError("unreachable")


def clean_url(url: str) -> str:
    """Remove tracking, so the same page always has the same address."""
    parts = urlsplit(url.strip())
    query = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if not key.lower().startswith("utm_") and key.lower() not in {"ref", "fbclid", "gclid"}
    ]
    return urlunsplit(
        (parts.scheme.lower(), parts.netloc.lower(), parts.path, urlencode(query), "")
    )


def is_web_link(url: str) -> bool:
    parts = urlsplit(url)
    return parts.scheme in ("http", "https") and bool(parts.netloc)


def html_to_text(fragment: str) -> str:
    """Plain text from a piece of HTML, such as a feed description."""
    if not fragment.strip():
        return ""
    try:
        text = lxml_html.fromstring(f"<div>{fragment}</div>").text_content()
    except (ValueError, lxml_html.etree.ParserError):
        return ""
    return " ".join(text.split())


def article_text(page: bytes) -> str | None:
    """The main text of an article, without menus, or None if it can't be read."""
    text = trafilatura.extract(page, include_comments=False, include_tables=False)
    text = (text or "").strip()
    return text if len(text) >= MIN_ARTICLE_CHARS else None
