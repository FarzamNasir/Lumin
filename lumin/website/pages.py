"""What all pages share: how they are built, and how long a copy of them may be kept."""

import hashlib
from collections.abc import Mapping
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any
from zoneinfo import ZoneInfo

from fastapi import Depends, Request, Response
from fastapi import Path as PathPart
from fastapi.templating import Jinja2Templates

from lumin.links import is_web_link, site_of
from lumin.website.limits import same_visitor, scramble
from lumin.website.services import Services, get_services

FOLDER = Path(__file__).parent
STATIC = FOLDER / "static"

Site = Annotated[Services, Depends(get_services)]
# The secret at the end of a link. Anything else never reaches the database.
Token = Annotated[str, PathPart(pattern=r"^[A-Za-z0-9_-]{16,64}$")]

# Neon's free database sleeps when nobody needs it, and its hours are limited. So Vercel keeps
# the public pages, and asks for a new one a few times a day.
KEEP = "public, max-age=0, s-maxage=21600, stale-while-revalidate=86400"
KEEP_SHORTLY = "public, max-age=0, s-maxage=60"
# For files, because their address changes with their content.
KEEP_FOREVER = "public, max-age=31536000, s-maxage=31536000, immutable"

# Pages about one person are never kept, never listed by search engines, and never tell
# another site their address, because that address is the key to them.
PRIVATE = {
    "Cache-Control": "private, no-store",
    "X-Robots-Tag": "noindex, nofollow",
    "Referrer-Policy": "no-referrer",
}
# For a page with a form that answers another form. The visitor's own browser may keep it, so
# that going back to it works. Otherwise it would ask whether to send the first form again.
PRIVATE_TO_RETURN_TO = PRIVATE | {"Cache-Control": "private, no-cache"}


@lru_cache
def static(name: str) -> str:
    """The address of a file, which changes with its content, so browsers can keep it forever."""
    version = hashlib.sha256((STATIC / name).read_bytes()).hexdigest()[:10]
    return f"/static/{name}?v={version}"


_templates = Jinja2Templates(directory=FOLDER / "templates")
_templates.env.trim_blocks = _templates.env.lstrip_blocks = True
_templates.env.globals["static"] = static
_templates.env.filters["site_of"] = site_of
_templates.env.tests["web_link"] = is_web_link


def page(
    request: Request,
    name: str,
    status_code: int = 200,
    headers: Mapping[str, str] = PRIVATE,
    **context: Any,
) -> Response:
    """Private unless a page says otherwise, so forgetting to say so is harmless."""
    return _templates.TemplateResponse(
        request, name, context, status_code=status_code, headers=dict(headers)
    )


def message(
    request: Request,
    title: str,
    *text: str,
    status_code: int = 200,
    button: tuple[str, str] | None = None,  # the address of a form without fields, and its label
    link: tuple[str, str] | None = None,
    time: str = "dawn",  # of the picture behind it
) -> Response:
    """A page that says one thing, with at most one button and one link."""
    return page(
        request,
        "message.html",
        status_code,
        title=title,
        text=text,
        button=button,
        link=link,
        time=time,
    )


def visitor(request: Request, site: Services) -> str:
    """Stands for the visitor's internet address, without revealing it."""
    return scramble(site.secret, same_visitor(address_of(request)))


def address_of(request: Request) -> str:
    # Vercel sets this header itself, so visitors can't invent one.
    return request.headers.get("x-real-ip") or (request.client.host if request.client else "")


def moment(when: datetime, timezone: str) -> str:
    """ "Saturday, 2 January at 8 am", in this time zone. The date and the hour each stay on one
    line."""
    local = when.astimezone(ZoneInfo(timezone))
    hour = f"{local.hour % 12 or 12}\u00a0{'am' if local.hour < 12 else 'pm'}"
    return f"{local:%A}, {local.day}\u00a0{local:%B} at {hour}"
