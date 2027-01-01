"""How often one visitor may do something, and how much AI the website may use.

Neither can stop an issue: readers who are already signed up always come first.
"""

import hashlib
import hmac
import ipaddress
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from lumin.db.models import Attempt, Subscriber, SubscriberStatus
from lumin.db.usage import ISSUES, WEBSITE, ai_use

HOUR, DAY = timedelta(hours=1), timedelta(days=1)

# For one internet address, email address or reader. These also protect against a person who
# fills in the forms by hand, whom the bot check lets through. Many people can share one
# internet address, at a university or on their phones, so it isn't too strict.
LIMITS = {
    "preview": ((5, HOUR), (6, DAY)),
    "signup": ((10, HOUR), (20, DAY)),
    "letter": ((3, DAY),),
    "reading": ((10, DAY),),
}

# Groq's free plan, for one day.
AI_CALLS, AI_TOKENS = 100, 200_000
# The website's own part of that.
WEBSITE_CALLS, WEBSITE_TOKENS = 25, 45_000
TOKENS_PER_ISSUE = 4_500
CALLS_PER_PREVIEW, TOKENS_PER_PREVIEW = 2, 3_500


def scramble(secret: bytes, value: str) -> str:
    """Stands for an internet or email address, without saying which one it is."""
    return hmac.new(secret, value.encode(), hashlib.sha256).hexdigest()


def same_visitor(address: str) -> str:
    """One person can use a whole block of the newer, longer addresses, so those count as one."""
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        return address
    if parsed.version == 4:
        return address
    return str(ipaddress.ip_network(f"{address}/64", strict=False))


def allow(session: Session, action: str, who: str, now: datetime) -> bool:
    """Whether this may happen once more. If so, it counts from now on."""
    session.execute(select(func.pg_advisory_xact_lock(func.hashtext(f"{action}/{who}"))))
    for most, period in LIMITS[action]:
        recent = select(func.count()).where(
            Attempt.action == action, Attempt.who == who, Attempt.occurred_at > now - period
        )
        if session.scalar(recent) >= most:
            return False
    session.add(Attempt(action=action, who=who, occurred_at=now))
    session.flush()
    return True


def ai_is_free(session: Session, now: datetime) -> bool:
    """Whether the website may use the AI once more, with enough left for the issues ahead."""
    calls, tokens = ai_use(session, now, WEBSITE)
    if calls + CALLS_PER_PREVIEW > WEBSITE_CALLS or tokens + TOKENS_PER_PREVIEW > WEBSITE_TOKENS:
        return False
    all_calls, all_tokens = ai_use(session, now)
    issue_calls, issue_tokens = ai_use(session, now, ISSUES)
    due = session.scalar(
        select(func.count()).where(
            Subscriber.status == SubscriberStatus.ACTIVE, Subscriber.next_send_at <= now + DAY
        )
    )
    # Yesterday's issues stop counting just as the next ones are due, so not both.
    calls = all_calls - issue_calls + max(issue_calls, due)
    tokens = all_tokens - issue_tokens + max(issue_tokens, due * TOKENS_PER_ISSUE)
    return calls + CALLS_PER_PREVIEW <= AI_CALLS and tokens + TOKENS_PER_PREVIEW <= AI_TOKENS
