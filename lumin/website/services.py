"""What the pages need from the outside world. The tests replace all of it."""

import hashlib
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import lru_cache
from typing import Any

import httpx

from lumin.config import get_settings
from lumin.db.runs import SessionFactory
from lumin.db.session import new_session
from lumin.delivery.mailer import Mailer
from lumin.llm import LLM
from lumin.website.bots import BotCheck

# Someone is looking at the page, so nothing may take long.
MAX_WAIT = 4  # seconds


@dataclass(frozen=True)
class Services:
    sessions: SessionFactory
    url: str  # the website's own address, for links in letters
    secret: bytes  # signs what a form brings back, and scrambles addresses
    bots: BotCheck | None
    mailer: Mailer | None
    new_llm: Callable[[], LLM] | None
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    memory: dict[str, Any] = field(default_factory=dict)  # what the public pages show

    @property
    def is_open(self) -> bool:
        """Whether people can sign up. Without a bot check, anyone could make Lumin send
        thousands of emails, so then it stays closed."""
        return self.bots is not None and self.mailer is not None


@lru_cache
def get_services() -> Services:
    settings = get_settings()
    site_key = settings.turnstile_site_key
    turnstile_secret = settings.turnstile_secret_key.get_secret_value()
    resend_key = settings.resend_api_key.get_secret_value()
    groq_key = settings.groq_api_key.get_secret_value()
    groq_client = httpx.Client(timeout=20)

    def new_llm() -> LLM:
        return LLM(groq_key, settings.llm_model, max_calls=3, client=groq_client, max_wait=MAX_WAIT)

    return Services(
        sessions=new_session,
        url=settings.base_url.rstrip("/"),
        # Made from a secret that exists anyway. If it changes, open forms are just read again.
        secret=hashlib.sha256(
            b"Lumin's website " + settings.database_url.get_secret_value().encode()
        ).digest(),
        bots=BotCheck(site_key, turnstile_secret) if site_key and turnstile_secret else None,
        mailer=Mailer(resend_key, settings.sender, attempts=2, max_wait=MAX_WAIT)
        if resend_key
        else None,
        new_llm=new_llm if groq_key else None,
    )
