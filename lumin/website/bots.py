"""Keeps programs from using the forms, with Cloudflare Turnstile.

The visitor's browser gets a token from Cloudflare, and the form brings it here. A token works
once and for five minutes.
"""

import logging
import uuid
from enum import StrEnum

import httpx

from lumin.logs import safe_error

log = logging.getLogger(__name__)

VERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
MAX_TOKEN = 2048
ATTEMPTS = 2


class Verdict(StrEnum):
    PERSON = "person"
    USED = "used"  # the form was sent twice, or stayed open for too long
    REFUSED = "refused"
    UNKNOWN = "unknown"  # Cloudflare can't be reached


class BotCheck:
    def __init__(self, site_key: str, secret_key: str, client: httpx.Client | None = None) -> None:
        self.site_key = site_key  # goes into the page
        self._secret_key = secret_key
        self._client = client or httpx.Client(timeout=6)

    def judge(self, token: str, address: str) -> Verdict:
        if not token or len(token) > MAX_TOKEN:
            return Verdict.REFUSED
        # With the same key, asking again after a lost answer doesn't use up the token.
        question = {
            "secret": self._secret_key,
            "response": token,
            "remoteip": address,
            "idempotency_key": str(uuid.uuid4()),
        }
        for _ in range(ATTEMPTS):
            try:
                answer = self._client.post(VERIFY_URL, data=question).json()
            except (httpx.HTTPError, ValueError) as problem:
                log.warning("Turnstile can't be reached (%s)", safe_error(problem))
                continue
            if answer.get("success"):
                return Verdict.PERSON
            problems = answer.get("error-codes") or []
            if "timeout-or-duplicate" in problems:
                return Verdict.USED
            if "internal-error" not in problems:
                log.warning("Turnstile refused a form: %s", ", ".join(problems))
                return Verdict.REFUSED
        return Verdict.UNKNOWN
