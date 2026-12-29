"""Preview an issue without sending anything:

python -m lumin.matching "new models and AI research" --avoid "crypto" [--weekly]
"""

import argparse
import logging
import sys
from datetime import UTC, datetime, timedelta

from lumin.config import get_settings
from lumin.db.models import Section
from lumin.db.session import new_session
from lumin.db.usage import record_usage
from lumin.llm import LLM
from lumin.logs import safe_error, setup_logging
from lumin.matching.picker import Period, Pick, pick
from lumin.matching.profile import Profile, describe, understand
from lumin.matching.shelf import load_candidates, load_trends

log = logging.getLogger("lumin.matching")


def main(arguments: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m lumin.matching", description="Preview an issue"
    )
    parser.add_argument("wants", help="what the reader wants, in their own words")
    parser.add_argument("--avoid", default="", help="what they never want to see")
    parser.add_argument("--weekly", action="store_true", help="preview a weekly issue")
    options = parser.parse_args(arguments)
    setup_logging()
    try:
        settings = get_settings()
        llm = LLM(settings.groq_api_key.get_secret_value(), settings.llm_model, max_calls=4)
        now = datetime.now(UTC)
        days, limit = (7, 10) if options.weekly else (1, 6)
        period = Period(now - timedelta(days=days), now, limit, options.weekly)
        profile = understand(options.wants, options.avoid, llm)
        with new_session() as session, session.begin():
            stories = load_candidates(session, period.covers_from, period.covers_until)
            trends = load_trends(session, period.covers_from, period.covers_until)
            picks = pick(stories, profile, period, llm, trends)
            record_usage(session, llm)
    except Exception as problem:
        log.error("Failed: %s", safe_error(problem))
        return 1
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stdout.write(preview(profile, picks) + "\n")
    return 0


def preview(profile: Profile, picks: list[Pick]) -> str:
    lines = [*describe(profile), ""]
    if not picks:
        lines.append("Nothing was good enough, so no email would be sent.")
    for section, title in (
        (Section.PERSONAL, "FOR YOU"),
        (Section.BIG_NEWS, "ALSO BIG IN AI"),
        (Section.TRENDING, "TRENDING IN AI"),
    ):
        chosen = [item for item in picks if item.section is section]
        if chosen:
            lines += [title, ""]
        for item in chosen:
            lines.append(f"* {item.story.headline}  [{item.score}]")
            if item.story.summary:
                lines.append(f"  {item.story.summary}")
            lines += [f"  Why you got this: {item.reason}", f"  {item.story.url}", ""]
    return "\n".join(lines)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
