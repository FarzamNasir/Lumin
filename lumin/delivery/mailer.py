"""The email client, for Resend's API.

Every send carries a key that names the issue. If a request is repeated with the same
key, Resend answers as before and doesn't send a second email.
"""

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

import httpx

from lumin.logs import safe_error

log = logging.getLogger(__name__)

API_URL = "https://api.resend.com"
ATTEMPTS = 4
MAX_WAIT_SECONDS = 30


class MailerUnavailable(Exception):
    """Nothing can be sent now. The next run should try again."""


class QuotaReached(MailerUnavailable):
    """The day's or month's allowance is used up."""


class Rejected(Exception):
    """Resend refuses this email. Others may still be fine."""


class AlreadyAccepted(Exception):
    """Resend already has a different version of this issue, from an earlier attempt."""


@dataclass(frozen=True)
class Email:
    to: str
    subject: str
    html: str
    text: str
    unsubscribe_url: str = ""  # empty for a letter that someone asked for, such as a confirmation


class Mailer:
    def __init__(
        self,
        api_key: str,
        sender: str,
        *,
        client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
        attempts: int = ATTEMPTS,
        max_wait: float = MAX_WAIT_SECONDS,
    ) -> None:
        """Someone who waits for a web page needs fewer attempts and shorter waits."""
        self._attempts, self._max_wait = attempts, max_wait
        self._client = client or httpx.Client(timeout=30)
        self._headers = {"Authorization": f"Bearer {api_key}"}
        self._sender = sender
        self._sleep = sleep

    def send(self, email: Email, key: str, send_at: datetime | None = None) -> str:
        """Hand over an email, to go out at `send_at` or now. Returns Resend's id for it."""
        body = {
            "from": self._sender,
            "to": [email.to],
            "subject": email.subject,
            "html": email.html,
            "text": email.text,
        }
        if email.unsubscribe_url:
            # Gives mail apps a working unsubscribe button of their own.
            body["headers"] = {
                "List-Unsubscribe": f"<{email.unsubscribe_url}>",
                "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
            }
        if send_at:
            body["scheduled_at"] = send_at.isoformat()
        return self._call("POST", "/emails", json=body, headers={"Idempotency-Key": key})["id"]

    def cancel(self, email_id: str) -> bool:
        """Stop a scheduled email. Returns False if it is too late."""
        try:
            self._call("POST", f"/emails/{email_id}/cancel")
        except Rejected:
            return False
        return True

    def last_event(self, email_id: str) -> str:
        """What happened to an email last, such as "delivered" or "bounced"."""
        return self._call("GET", f"/emails/{email_id}").get("last_event") or ""

    def _call(
        self, method: str, path: str, *, json: dict | None = None, headers: dict | None = None
    ) -> dict:
        for attempt in range(1, self._attempts + 1):
            wait = 2.0**attempt
            try:
                response = self._client.request(
                    method, API_URL + path, json=json, headers=self._headers | (headers or {})
                )
            except httpx.TransportError as problem:
                reason = safe_error(problem)
            else:
                if response.is_success:
                    return response.json()
                reason = self._explain(response)
                wait = float(response.headers.get("retry-after", wait))
            if attempt < self._attempts and wait <= self._max_wait:
                log.warning("Resend: %s, waiting %.0fs", reason, wait)
                self._sleep(wait)
            else:
                break
        raise MailerUnavailable(reason)

    @staticmethod
    def _explain(response: httpx.Response) -> str:
        """Name the problem if trying again could help, and raise it if not.

        Uses only Resend's error names, because its messages can repeat an address.
        """
        try:
            name = str(response.json().get("name", ""))
        except (ValueError, AttributeError):
            name = ""
        reason = f"HTTP {response.status_code} {name}".strip()
        match response.status_code:
            case 429 if name.endswith("quota_exceeded"):
                raise QuotaReached(reason)
            case 409 if name == "invalid_idempotent_request":
                raise AlreadyAccepted(reason)
            case 401 | 403:
                raise MailerUnavailable(reason)  # the key or the domain, so nobody's email works
            case status if status in (408, 409, 429) or status >= 500:
                return reason
        raise Rejected(reason)
