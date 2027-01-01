"""The website. Vercel runs the `app` in this file.

Loading it needs no settings and no database, because Vercel also does that while it builds.
"""

import logging
import traceback

from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from sqlalchemy.exc import DBAPIError
from starlette.exceptions import HTTPException
from starlette.staticfiles import StaticFiles

from lumin.logs import safe_error
from lumin.website import joining, managing, showing
from lumin.website.joining import HOME
from lumin.website.pages import KEEP_FOREVER, STATIC, message

log = logging.getLogger(__name__)

# Plenty for two descriptions in any script, and what Lumin understood from them.
MAX_BODY = 100_000

BOT_CHECK = "https://challenges.cloudflare.com"
# What browsers may load on these pages. So even if someone could put a script of their own
# into one, it wouldn't run.
CONTENT = "; ".join(
    (
        "default-src 'none'",
        f"script-src 'self' {BOT_CHECK}",
        "style-src 'self'",
        "img-src 'self'",
        "font-src 'self'",
        "connect-src 'self'",
        f"frame-src 'self' {BOT_CHECK}",
        "form-action 'self'",
        "base-uri 'none'",
        "frame-ancestors 'none'",
    )
)
SECURITY = {
    "Content-Security-Policy": CONTENT,
    "Cross-Origin-Opener-Policy": "same-origin",
    "Permissions-Policy": "camera=(), geolocation=(), microphone=()",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "X-Content-Type-Options": "nosniff",
}


def create_app() -> FastAPI:
    app = FastAPI(
        openapi_url=None,  # no pages that describe the forms to programs
        max_body_size=MAX_BODY,
        form_limits={"max_fields": 200, "max_files": 0},
    )
    for part in (showing, joining, managing):
        app.include_router(part.router)
    app.mount("/static", StaticFiles(directory=STATIC))
    app.middleware("http")(_protect)
    app.exception_handler(HTTPException)(_explain)
    app.exception_handler(RequestValidationError)(_explain_bad_request)
    return app


async def _protect(request: Request, call_next) -> Response:
    """Add the headers above, and turn every surprise into a friendly page."""
    try:
        response = await call_next(request)
    except Exception as problem:
        log.error("%s failed: %s", _which(request), _describe(problem))
        # The database may just be waking up, so this is worth another try.
        status = 503 if isinstance(problem, DBAPIError) else 500
        response = message(
            request,
            "Something went wrong",
            "It isn't your fault. Please go back and try again in a few minutes.",
            status_code=status,
        )
    if request.url.path.startswith("/static/") and response.status_code == 200:
        response.headers["Cache-Control"] = KEEP_FOREVER
    for name, value in SECURITY.items():
        response.headers.setdefault(name, value)
    return response


def _explain(request: Request, problem: HTTPException) -> Response:
    if problem.status_code in (404, 405):
        title, text = "There's nothing here", "The address may have a typo."
        return message(request, title, text, status_code=problem.status_code, link=HOME)
    title, text = "That didn't work", "Please go back and try again."
    return message(request, title, text, status_code=problem.status_code)


def _explain_bad_request(request: Request, problem: RequestValidationError) -> Response:
    """Nobody gets here with our own links and forms, unless a link was cut off."""
    if any(error["loc"][0] == "path" for error in problem.errors()):
        return message(
            request,
            "This link doesn't work",
            "It may have been cut off. Use the link in your newest email from Lumin.",
            status_code=404,
            link=HOME,
        )
    title, text = "That didn't work", "Please go back, reload the page and try again."
    return message(request, title, text, status_code=422)


def _which(request: Request) -> str:
    """The page without what is secret about it: "GET /manage/{token}"."""
    route = request.scope.get("route")
    return f"{request.method} {getattr(route, 'path', 'an unknown page')}"


def _describe(problem: Exception) -> str:
    """What went wrong and where, without the data that was involved."""
    ours = [
        step for step in traceback.extract_tb(problem.__traceback__) if "lumin" in step.filename
    ]
    where = f" at {ours[-1].name}, line {ours[-1].lineno}" if ours else ""
    return safe_error(problem) + where


app = create_app()
