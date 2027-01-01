"""Keeps count of AI calls and emails, so the jobs and the website can share the allowances."""

from collections.abc import Collection
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from lumin.db.models import Usage
from lumin.llm import LLM

# Every kind of AI call belongs to one of these groups, because each has its own limit.
NEWSROOM = ("grouping", "triage", "summary", "trends", "trend text", "trend check")
ISSUES = ("matching",)
WEBSITE = ("preview", "profile")  # a visitor's first look, and a reader's new description


def record_usage(session: Session, llm: LLM, purpose: str = "") -> None:
    """With a `purpose`, all calls count as that, whatever they were for."""
    for use in llm.used:
        session.add(
            Usage(
                provider="groq",
                purpose=purpose or use.purpose,
                input_tokens=use.input,
                output_tokens=use.output,
            )
        )


def ai_use(
    session: Session, now: datetime, purposes: Collection[str] | None = None
) -> tuple[int, int]:
    """The AI calls and tokens of the last 24 hours, for these purposes or for all of them."""
    query = select(
        func.coalesce(func.sum(Usage.requests), 0),
        func.coalesce(func.sum(Usage.input_tokens + Usage.output_tokens), 0),
    ).where(Usage.provider == "groq", Usage.occurred_at > now - timedelta(days=1))
    if purposes is not None:
        query = query.where(Usage.purpose.in_(purposes))
    calls, tokens = session.execute(query).one()
    return calls, tokens


def emails_sent(session: Session, since: datetime, purpose: str | None = None) -> int:
    query = select(func.coalesce(func.sum(Usage.requests), 0)).where(
        Usage.provider == "resend", Usage.occurred_at >= since
    )
    if purpose is not None:
        query = query.where(Usage.purpose == purpose)
    return session.scalar(query)
