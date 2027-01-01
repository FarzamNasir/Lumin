"""The AI client. Answers always arrive as checked, typed data.

Groq's free tier is small, so every call is counted and Lumin stops before the
limit instead of failing halfway through.
"""

import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TypeVar

import httpx
from pydantic import BaseModel, ConfigDict, ValidationError

from lumin.logs import safe_error

log = logging.getLogger(__name__)

API_URL = "https://api.groq.com/openai/v1/chat/completions"
MAX_WAIT_SECONDS = 90
ATTEMPTS = 4
BAD_ANSWERS = 2


class LLMUnavailable(Exception):
    """The AI can't answer now. Work that needs it should wait for the next run."""


class UnusableAnswer(Exception):
    """The AI works, but can't handle this request. Other requests may still succeed."""


class Answer(BaseModel):
    """Base for answer formats. Groq's strict mode allows no extra or missing fields."""

    model_config = ConfigDict(extra="forbid")


@dataclass(frozen=True)
class Tokens:
    purpose: str
    input: int
    output: int


@dataclass(frozen=True)
class _Limits:
    """Groq's allowance of tokens per minute, as of its last answer."""

    total: int
    left: int
    full_in: float
    seen_at: float


AnswerT = TypeVar("AnswerT", bound=Answer)


class LLM:
    def __init__(
        self,
        api_key: str,
        model: str,
        *,
        max_calls: int,
        client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
        max_wait: float = MAX_WAIT_SECONDS,
    ) -> None:
        self.calls_left = max_calls
        self.used: list[Tokens] = []
        self._model = model
        self._client = client or httpx.Client(timeout=90)
        self._headers = {"Authorization": f"Bearer {api_key}"}
        self._sleep = sleep
        self._max_wait = max_wait
        self._limits: _Limits | None = None

    def ask(
        self,
        purpose: str,
        instructions: str,
        content: str,
        answer: type[AnswerT],
        max_output: int,
        *,
        effort: str = "low",
    ) -> AnswerT:
        """`effort` is how long the AI thinks first. That costs output tokens too."""
        request = {
            "model": self._model,
            "temperature": 0.2,
            "reasoning_effort": effort,
            "include_reasoning": False,
            "max_completion_tokens": max_output,
            "messages": [
                {"role": "system", "content": instructions},
                {"role": "user", "content": content},
            ],
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": answer.__name__,
                    "strict": True,
                    "schema": answer.model_json_schema(),
                },
            },
        }
        self._wait_for_tokens(len(instructions + content) // 3 + max_output)

        bad_answers = 0
        for attempt in range(1, ATTEMPTS + 1):
            if self.calls_left <= 0:
                raise LLMUnavailable("call limit for this run reached")
            self.calls_left -= 1
            try:
                response = self._client.post(API_URL, headers=self._headers, json=request)
            except httpx.TransportError as error:
                log.warning("AI connection problem: %s", type(error).__name__)
                self._pause(2**attempt)
                continue

            self._remember_limits(response)
            if response.status_code == 429 or response.status_code >= 500:
                wait = float(response.headers.get("retry-after", 2**attempt))
                log.warning("AI returned %s, waiting %.0fs", response.status_code, wait)
                self._pause(wait + 1)
                continue
            if response.status_code != 200 and not _is_bad_json(response):
                # 401, 403 or 404: a wrong key or a retired model. Retrying can't help.
                raise LLMUnavailable(f"HTTP {response.status_code}: {_error_code(response)}")

            reason = "invalid JSON" if response.status_code == 200 else _error_message(response)
            if response.status_code == 200:
                body = response.json()
                usage = body.get("usage", {})
                self.used.append(
                    Tokens(
                        purpose, usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0)
                    )
                )
                try:
                    return answer.model_validate_json(body["choices"][0]["message"]["content"])
                except (ValidationError, KeyError, IndexError, TypeError) as error:
                    reason = safe_error(error)
            log.warning("AI gave an unusable answer for %s: %s", purpose, reason)
            bad_answers += 1
            if bad_answers == BAD_ANSWERS:
                raise UnusableAnswer(reason)
        raise LLMUnavailable("too many failed attempts")

    def _pause(self, seconds: float) -> None:
        if seconds > self._max_wait:
            raise LLMUnavailable(f"limit resets in {seconds:.0f}s")
        self._sleep(seconds)

    def _wait_for_tokens(self, needed: int) -> None:
        """Wait for the per-minute allowance to refill, rather than being refused."""
        limits = self._limits
        if limits is None or needed <= limits.left:
            return
        # The allowance refills steadily, so wait only for the part that's missing.
        share = min(1, (needed - limits.left) / max(1, limits.total - limits.left))
        wait = limits.seen_at + limits.full_in * share - time.monotonic()
        if wait > 0:
            self._sleep(min(wait, 61))

    def _remember_limits(self, response: httpx.Response) -> None:
        headers = response.headers
        try:
            self._limits = _Limits(
                total=int(headers["x-ratelimit-limit-tokens"]),
                left=int(headers["x-ratelimit-remaining-tokens"]),
                full_in=parse_duration(headers["x-ratelimit-reset-tokens"]),
                seen_at=time.monotonic(),
            )
        except (KeyError, ValueError):
            self._limits = None


def parse_duration(value: str) -> float:
    """Read Groq's durations, such as '7.66s', '2m59.56s' and '120ms'."""
    units = {"h": 3600, "m": 60, "s": 1, "ms": 0.001}
    parts = re.findall(r"([\d.]+)(ms|h|m|s)", value)
    return sum(float(number) * units[unit] for number, unit in parts)


def _error_code(response: httpx.Response) -> str:
    try:
        return str(response.json()["error"].get("code", "unknown"))
    except (ValueError, KeyError, AttributeError, TypeError):
        return "unknown"


def _error_message(response: httpx.Response) -> str:
    """Groq's explanation, without the failed answer that it also returns."""
    try:
        return str(response.json()["error"].get("message", "unknown"))[:120]
    except (ValueError, KeyError, AttributeError, TypeError):
        return "unknown"


def _is_bad_json(response: httpx.Response) -> bool:
    return response.status_code == 400 and _error_code(response) == "json_validate_failed"
