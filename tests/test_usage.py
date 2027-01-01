import re
from datetime import UTC, datetime, timedelta

from lumin.db.models import Usage
from lumin.db.usage import ISSUES, NEWSROOM, WEBSITE, ai_use, emails_sent
from tests.conftest import ROOT

NOW = datetime(2027, 1, 8, 12, tzinfo=UTC)


def test_every_ai_call_counts_towards_somebodys_limit():
    """The newsroom's limit once missed its newest call, because nothing pointed it out."""
    code = "\n".join(path.read_text(encoding="utf-8") for path in (ROOT / "lumin").rglob("*.py"))
    asked = set(re.findall(r'\.ask\(\s*"([^"]+)"', code))
    # A preview takes two calls, and both count as that.
    renamed = set(re.findall(r'_record\(site, llm, "([^"]+)"', code))
    assert renamed == {"preview", "profile"}
    assert asked | renamed == {*NEWSROOM, *ISSUES, *WEBSITE}


def test_ai_use_covers_one_day_and_only_the_chosen_calls(session):
    for purpose, hours_ago in (("triage", 1), ("trend check", 23), ("triage", 25), ("matching", 2)):
        session.add(
            Usage(
                provider="groq",
                purpose=purpose,
                input_tokens=1000,
                output_tokens=100,
                occurred_at=NOW - timedelta(hours=hours_ago),
            )
        )
    session.add(Usage(provider="resend", purpose="issue", occurred_at=NOW))
    session.flush()
    assert ai_use(session, NOW, NEWSROOM) == (2, 2200)
    assert ai_use(session, NOW) == (3, 3300)
    assert ai_use(session, NOW, ()) == (0, 0)


def test_emails_are_counted_from_a_moment_on(session):
    for purpose, hours_ago in (("issue", 1), ("letter", 2), ("issue", 30)):
        when = NOW - timedelta(hours=hours_ago)
        session.add(Usage(provider="resend", purpose=purpose, occurred_at=when))
    session.flush()
    today = NOW.replace(hour=0)
    assert emails_sent(session, today) == 2
    assert emails_sent(session, today, "issue") == 1
