"""Records each job run, and makes sure that only one runs at a time."""

from collections.abc import Callable
from datetime import datetime, timedelta

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from lumin.db.models import JobRun, JobStatus
from lumin.db.usage import record_usage
from lumin.llm import LLM

SessionFactory = Callable[[], Session]

# A run that crashed can't mark itself as finished. After this long it no longer counts.
STUCK_AFTER = timedelta(minutes=30)


class AlreadyRunning(Exception):
    """Another run started recently and hasn't finished."""


class JobFailed(Exception):
    """The run finished, but too much went wrong to ignore."""


def start_run(sessions: SessionFactory, job: str, now: datetime) -> int:
    with sessions() as session, session.begin():
        # Two runs can start in the same second. The lock makes the second one wait here
        # until the first is recorded, and then it finds that run below.
        session.execute(select(func.pg_advisory_xact_lock(func.hashtext(job))))
        busy = session.scalar(
            select(JobRun.id).where(
                JobRun.job == job,
                JobRun.status == JobStatus.RUNNING,
                JobRun.started_at > now - STUCK_AFTER,
            )
        )
        if busy:
            raise AlreadyRunning
        run = JobRun(job=job, started_at=now)
        session.add(run)
        session.flush()
        return run.id


def finish_run(
    sessions: SessionFactory, run_id: int, llm: LLM, stats: dict[str, int], error: str | None
) -> None:
    stats["ai_calls"] = len(llm.used)
    stats["ai_tokens"] = sum(use.input + use.output for use in llm.used)
    with sessions() as session, session.begin():
        record_usage(session, llm)
        session.execute(
            update(JobRun)
            .where(JobRun.id == run_id)
            .values(
                status=JobStatus.FAILED if error else JobStatus.SUCCEEDED,
                stats=stats,
                error=error,
                finished_at=func.now(),
            )
        )
