"""Keeps count of AI use, so the jobs can share one daily allowance."""

from sqlalchemy.orm import Session

from lumin.db.models import Usage
from lumin.llm import LLM


def record_usage(session: Session, llm: LLM) -> None:
    for use in llm.used:
        session.add(
            Usage(
                provider="groq",
                purpose=use.purpose,
                input_tokens=use.input,
                output_tokens=use.output,
            )
        )
