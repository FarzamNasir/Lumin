"""Run with `python -m lumin.newsroom`, or add `report` to only show the shelf."""

import logging
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

from lumin.config import get_settings
from lumin.db.runs import AlreadyRunning, JobFailed
from lumin.db.session import new_session
from lumin.llm import LLM
from lumin.logs import safe_error, setup_logging
from lumin.newsroom import job
from lumin.newsroom.report import shelf

log = logging.getLogger("lumin.newsroom")


def main(arguments: list[str]) -> int:
    setup_logging()
    try:
        succeeded = arguments == ["report"] or _run()
        _report()
    except Exception as problem:
        # Never print the full error: job logs are public.
        log.error("Failed: %s", safe_error(problem))
        return 1
    return 0 if succeeded else 1


def _run() -> bool:
    settings = get_settings()
    key = settings.groq_api_key.get_secret_value()
    if not key:
        log.error("GROQ_API_KEY is missing")
        return False
    try:
        stats = job.run(new_session, LLM(key, settings.llm_model, max_calls=job.MAX_CALLS_PER_RUN))
    except AlreadyRunning:
        log.info("Another run is in progress, so there is nothing to do")
    except JobFailed as problem:
        log.error("Finished with a problem: %s", problem)
        return False
    else:
        log.info("Finished: %s", stats)
    return True


def _report() -> None:
    with new_session() as session:
        report = shelf(session, datetime.now(UTC))
    if summary_file := os.getenv("GITHUB_STEP_SUMMARY"):
        Path(summary_file).write_text(report, encoding="utf-8")
    else:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stdout.write(report + "\n")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
