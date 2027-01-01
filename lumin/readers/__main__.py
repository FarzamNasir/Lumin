"""Manage readers from your own computer:

python -m lumin.readers add you@example.com --name You --timezone Asia/Karachi \\
    --frequency weekdays --wants "new models and AI research" --avoid "crypto"
python -m lumin.readers list
python -m lumin.readers change you@example.com --frequency weekly --day friday
python -m lumin.readers now you@example.com     # make their next issue due now
python -m lumin.readers stop you@example.com

Never use this in a GitHub job. It prints personal details, and those logs are public.
"""

import argparse
import logging
import sys
from dataclasses import replace
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from lumin.config import get_settings
from lumin.db.models import Subscriber, SubscriberStatus
from lumin.db.session import new_session
from lumin.db.usage import record_usage
from lumin.llm import LLM
from lumin.logs import safe_error, setup_logging
from lumin.matching.profile import Profile, describe, understand
from lumin.readers import add_reader, change_schedule, profile_of, save_profile, schedule_of, stop
from lumin.schedule import Frequency, Schedule, is_valid_timezone

log = logging.getLogger("lumin.readers")

DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


class NotPossible(Exception):
    """A mistake in the command, explained in plain words."""


def main(arguments: list[str]) -> int:
    options = _parser().parse_args(arguments)
    setup_logging()
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        with new_session() as session, session.begin():
            lines = options.action(session, options, datetime.now(UTC))
    except NotPossible as problem:
        log.error("%s", problem)
        return 1
    except Exception as problem:
        log.error("Failed: %s", safe_error(problem))
        return 1
    sys.stdout.write("\n".join(lines) + "\n")
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m lumin.readers", description="Manage readers")
    actions = parser.add_subparsers(required=True)
    for name, action in (
        ("add", _add),
        ("list", _list),
        ("change", _change),
        ("now", _now),
        ("stop", _stop),
    ):
        command = actions.add_parser(name)
        command.set_defaults(action=action)
        if name != "list":
            command.add_argument("email")
        if name in ("add", "change"):
            command.add_argument("--timezone", required=name == "add")
            command.add_argument("--frequency", choices=[f.value for f in Frequency])
            command.add_argument("--day", choices=DAYS, help="for weekly issues")
            command.add_argument("--wants")
            command.add_argument("--avoid")
            command.add_argument("--big-news", choices=["on", "off"])
            command.add_argument("--trends", choices=["on", "off"])
        if name == "add":
            command.add_argument("--name", default="")
    return parser


def _add(session: Session, options: argparse.Namespace, now: datetime) -> list[str]:
    email = options.email.strip().lower()
    if session.scalar(select(Subscriber.id).where(Subscriber.email == email)):
        raise NotPossible("This reader already exists. Use `change` instead.")
    schedule = _schedule(options, Schedule(Frequency.DAILY, "UTC"))
    profile = _profile(session, options, Profile())
    reader = add_reader(session, email, options.name, schedule, profile, now)
    return [*describe(profile), "", _line(reader)]


def _change(session: Session, options: argparse.Namespace, now: datetime) -> list[str]:
    reader = _find(session, options.email)
    lines = []
    old = profile_of(session, reader)
    profile = _profile(session, options, old)
    if profile != old:
        save_profile(session, reader, profile)
        lines = [*describe(profile), ""]
    schedule = _schedule(options, schedule_of(reader))
    if schedule != schedule_of(reader):
        change_schedule(session, reader, schedule, now)
    return [*lines, _line(reader)]


def _now(session: Session, options: argparse.Namespace, now: datetime) -> list[str]:
    reader = _find(session, options.email)
    if reader.status is not SubscriberStatus.ACTIVE:
        raise NotPossible("This reader gets no email, so nothing can be due.")
    reader.next_send_at = now
    return [_line(reader), "The next run of `python -m lumin.delivery` sends it."]


def _stop(session: Session, options: argparse.Namespace, now: datetime) -> list[str]:
    reader = _find(session, options.email)
    waiting = stop(session, reader, SubscriberStatus.UNSUBSCRIBED)
    note = "The next delivery run cancels the issue that is waiting." if waiting else ""
    return [_line(reader), note]


def _list(session: Session, options: argparse.Namespace, now: datetime) -> list[str]:
    readers = session.scalars(select(Subscriber).order_by(Subscriber.created_at)).all()
    return [_line(reader) for reader in readers] or ["No readers yet."]


def _find(session: Session, email: str) -> Subscriber:
    reader = session.scalar(select(Subscriber).where(Subscriber.email == email.strip().lower()))
    if reader is None:
        raise NotPossible("There is no reader with this address.")
    return reader


def _schedule(options: argparse.Namespace, old: Schedule) -> Schedule:
    timezone = options.timezone or old.timezone
    if not is_valid_timezone(timezone):
        raise NotPossible('Unknown time zone. Use a name such as "Asia/Karachi".')
    return Schedule(
        Frequency(options.frequency) if options.frequency else old.frequency,
        timezone,
        DAYS.index(options.day) if options.day else old.weekly_day,
        old.hour,
    )


def _profile(session: Session, options: argparse.Namespace, old: Profile) -> Profile:
    profile = old
    if options.wants is not None or options.avoid is not None:
        wants = old.wants if options.wants is None else options.wants
        avoids = old.avoids if options.avoid is None else options.avoid
        profile = _understand(session, wants, avoids)
    return replace(
        profile,
        big_news=options.big_news == "on" if options.big_news else old.big_news,
        trends=options.trends == "on" if options.trends else old.trends,
    )


def _understand(session: Session, wants: str, avoids: str) -> Profile:
    settings = get_settings()
    llm = LLM(settings.groq_api_key.get_secret_value(), settings.llm_model, max_calls=2)
    profile = understand(wants, avoids, llm)
    record_usage(session, llm)
    return profile


def _line(reader: Subscriber) -> str:
    when = reader.frequency.value
    if reader.frequency is Frequency.WEEKLY:
        when += f" on {DAYS[reader.weekly_day]}"
    if reader.next_send_at is None:
        return f"{reader.email}: {reader.status.value}"
    local = reader.next_send_at.astimezone(ZoneInfo(reader.timezone))
    return f"{reader.email}: {when}, next issue {local:%A %d %B, %H:%M} {reader.timezone}"


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
