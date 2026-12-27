"""Logging that is safe to publish.

Lumin's repository is public, so anyone can read its job logs. Never log a
reader's name or email, and never log a raw exception: use `safe_error`.
"""

import logging

import httpx
from pydantic import ValidationError
from sqlalchemy.exc import DBAPIError


def setup_logging() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    # These log every request at INFO.
    for name in ("httpx", "httpcore", "trafilatura", "huggingface_hub", "fastembed"):
        logging.getLogger(name).setLevel(logging.ERROR)


def safe_error(error: BaseException) -> str:
    """Describe an error without repeating data that it may contain."""
    name = type(error).__name__
    if isinstance(error, DBAPIError):
        # The full message can repeat an email address or the server's address.
        rule = getattr(getattr(error.orig, "diag", None), "constraint_name", None)
        return f"{name} ({rule})" if rule else name
    if isinstance(error, httpx.HTTPStatusError):
        return f"HTTP {error.response.status_code}"
    if isinstance(error, ValidationError):
        problems = (f"{'.'.join(map(str, e['loc']))} {e['type']}" for e in error.errors()[:3])
        return f"{name} ({', '.join(problems)})"
    return name
