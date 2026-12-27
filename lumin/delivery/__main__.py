"""Run with `python -m lumin.delivery`. Prepares and schedules every issue that is due."""

import logging
import os
import sys
from pathlib import Path

from lumin.config import get_settings
from lumin.db.runs import AlreadyRunning, JobFailed
from lumin.db.session import new_session
from lumin.delivery import job
from lumin.delivery.mailer import Mailer
from lumin.llm import LLM
from lumin.logs import safe_error, setup_logging

log = logging.getLogger("lumin.delivery")

MAX_AI_CALLS = 60


def main() -> int:
    setup_logging()
    try:
        settings = get_settings()
        resend_key = settings.resend_api_key.get_secret_value()
        if not resend_key:
            log.error("RESEND_API_KEY is missing")
            return 1
        stats = job.run(
            new_session,
            LLM(
                settings.groq_api_key.get_secret_value(), settings.llm_model, max_calls=MAX_AI_CALLS
            ),
            Mailer(resend_key, settings.sender),
            settings.base_url,
        )
    except AlreadyRunning:
        log.info("Another run is in progress, so there is nothing to do")
        return 0
    except JobFailed as problem:
        log.error("Finished with a problem: %s", problem)
        return 1
    except Exception as problem:
        # Never print the full error: job logs are public.
        log.error("Failed: %s", safe_error(problem))
        return 1
    log.info("Finished: %s", stats)
    if summary_file := os.getenv("GITHUB_STEP_SUMMARY"):
        Path(summary_file).write_text(_summary(stats), encoding="utf-8")
    return 0


def _summary(stats: dict[str, int]) -> str:
    """Only totals, because this page is public."""
    rows = "\n".join(f"| {name.replace('_', ' ')} | {count} |" for name, count in stats.items())
    return f"# Delivery\n\n| | |\n|---|---|\n{rows}\n"


if __name__ == "__main__":
    sys.exit(main())
