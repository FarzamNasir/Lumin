"""Small helpers for web addresses. The website uses them too, so they need no other packages."""

from urllib.parse import urlsplit


def is_web_link(url: str) -> bool:
    parts = urlsplit(url)
    return parts.scheme in ("http", "https") and bool(parts.netloc)


def site_of(url: str) -> str:
    """The site a link leads to, as readers know it: "example.com"."""
    return (urlsplit(url).hostname or "").removeprefix("www.")
