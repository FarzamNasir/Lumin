"""Checks that the database itself refuses anything that would break a promise to readers."""

from datetime import UTC, datetime, timedelta

import pytest
from alembic import command
from sqlalchemy import inspect, select, text
from sqlalchemy.exc import IntegrityError

from lumin.db.models import (
    Article,
    Base,
    Issue,
    IssueStory,
    Preferences,
    Section,
    Source,
    SourceKind,
    Story,
    StoryStatus,
    Subscriber,
    SubscriberStatus,
)
from lumin.db.session import make_engine
from lumin.schedule import Frequency
from tests.conftest import alembic_config

SLOT = datetime(2027, 1, 8, 8, tzinfo=UTC)


def add_subscriber(session, email="reader@example.com", **changes) -> Subscriber:
    values = {
        "email": email,
        "name": "Reader",
        "status": SubscriberStatus.ACTIVE,
        "timezone": "Asia/Karachi",
        "frequency": Frequency.DAILY,
        "next_send_at": SLOT,
        "manage_token": f"token-{email}",
    }
    subscriber = Subscriber(**(values | changes))
    session.add(subscriber)
    session.flush()
    return subscriber


def add_issue(session, subscriber, slot=SLOT) -> Issue:
    issue = Issue(
        subscriber_id=subscriber.id,
        frequency=Frequency.DAILY,
        slot_at=slot,
        covers_from=slot - timedelta(days=1),
        covers_until=slot - timedelta(hours=3),
    )
    session.add(issue)
    session.flush()
    return issue


def add_story(session, **changes) -> Story:
    values = {"headline": "A model was released", "url": "https://example.com/a"}
    story = Story(**(values | changes))
    session.add(story)
    session.flush()
    return story


def send(session, issue, story, position=1, revision=1, subscriber_id=None) -> None:
    session.add(
        IssueStory(
            issue_id=issue.id,
            subscriber_id=subscriber_id or issue.subscriber_id,
            story_id=story.id,
            story_revision=revision,
            section=Section.PERSONAL,
            position=position,
        )
    )
    session.flush()


def refused(rule: str):
    return pytest.raises(IntegrityError, match=rule)


# ── Migrations ──────────────────────────────────────────────────────────────


def test_migrations_match_the_models(engine):
    command.check(alembic_config(engine.url))


def test_migrations_can_be_undone_and_redone(fresh_database):
    url = fresh_database("migrations")
    config = alembic_config(url)
    engine = make_engine(url)
    command.upgrade(config, "head")
    assert set(Base.metadata.tables) < set(inspect(engine).get_table_names())
    command.downgrade(config, "base")
    assert inspect(engine).get_table_names() == ["alembic_version"]
    command.upgrade(config, "head")
    engine.dispose()


def test_stories_from_before_matching_get_a_time(fresh_database):
    """Real stories already exist when this update reaches the live database."""
    url = fresh_database("older")
    config = alembic_config(url)
    engine = make_engine(url)
    command.upgrade(config, "0002")
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO stories (headline, url, status, importance, first_seen_at) VALUES "
                "('kept', 'https://x.test/a', 'ready', 50, '2026-12-20T00:00Z'), "
                "('waiting', 'https://x.test/b', 'new', NULL, '2026-12-20T00:00Z')"
            )
        )
    command.upgrade(config, "head")
    with engine.connect() as connection:
        times = dict(connection.execute(text("SELECT headline, ready_at FROM stories")).all())
    engine.dispose()
    assert times == {"kept": datetime(2026, 12, 20, tzinfo=UTC), "waiting": None}


# ── Readers ─────────────────────────────────────────────────────────────────


def test_email_must_be_lowercase(session):
    with refused("email_lowercase"):
        add_subscriber(session, email="Reader@Example.com")


def test_email_is_unique(session):
    add_subscriber(session)
    with refused("uq_subscribers_email"):
        add_subscriber(session, manage_token="another")


@pytest.mark.parametrize("status", [s for s in SubscriberStatus if s != SubscriberStatus.ACTIVE])
def test_only_active_readers_can_be_scheduled(session, status):
    with refused("only_active_is_scheduled"):
        add_subscriber(session, status=status)


def test_active_readers_always_have_a_next_issue(session):
    with refused("only_active_is_scheduled"):
        add_subscriber(session, next_send_at=None)


def test_unknown_frequency_is_refused(session):
    subscriber = add_subscriber(session)
    with refused("ck_subscribers_frequency"):
        session.execute(
            text("UPDATE subscribers SET frequency = 'hourly' WHERE id = :id"),
            {"id": subscriber.id},
        )


def test_preferences_have_safe_defaults(session):
    subscriber = add_subscriber(session)
    session.add(Preferences(subscriber_id=subscriber.id))
    session.flush()
    saved = session.scalars(select(Preferences).execution_options(populate_existing=True)).one()
    assert saved.big_news is True
    assert saved.blocked_terms == []


def test_long_descriptions_are_refused(session):
    subscriber = add_subscriber(session)
    session.add(Preferences(subscriber_id=subscriber.id, wants="x" * 1001))
    with refused("wants_length"):
        session.flush()


def test_database_errors_have_a_part_that_is_safe_to_log(session):
    add_subscriber(session, email="private@example.com")
    with pytest.raises(IntegrityError) as error:
        add_subscriber(session, email="private@example.com", manage_token="another")
    # The full message repeats the email, and job logs are public.
    # Jobs must log only the constraint name.
    assert "private@example.com" in str(error.value)
    assert error.value.orig.diag.constraint_name == "uq_subscribers_email"


# ── Issues ──────────────────────────────────────────────────────────────────


def test_one_issue_per_reader_per_slot(session):
    subscriber = add_subscriber(session)
    add_issue(session, subscriber)
    with refused("uq_issues_subscriber_id_slot_at"):
        add_issue(session, subscriber)


def test_two_readers_can_share_a_slot(session):
    add_issue(session, add_subscriber(session))
    add_issue(session, add_subscriber(session, email="second@example.com"))


def test_a_reader_never_gets_the_same_story_twice(session):
    subscriber = add_subscriber(session)
    story = add_story(session)
    send(session, add_issue(session, subscriber), story)
    tomorrow = add_issue(session, subscriber, SLOT + timedelta(days=1))
    with refused("uq_issue_stories_subscriber_id_story_id_story_revision"):
        send(session, tomorrow, story)


def test_a_major_development_can_be_sent_again(session):
    subscriber = add_subscriber(session)
    story = add_story(session)
    send(session, add_issue(session, subscriber), story)
    tomorrow = add_issue(session, subscriber, SLOT + timedelta(days=1))
    send(session, tomorrow, story, revision=2)


def test_a_story_cannot_be_recorded_against_the_wrong_reader(session):
    issue = add_issue(session, add_subscriber(session))
    other = add_subscriber(session, email="second@example.com")
    with refused("fk_issue_stories_issue_id"):
        send(session, issue, add_story(session), subscriber_id=other.id)


def test_deleting_a_reader_removes_their_history(session):
    subscriber = add_subscriber(session)
    session.add(Preferences(subscriber_id=subscriber.id))
    send(session, add_issue(session, subscriber), add_story(session))
    session.delete(subscriber)
    session.flush()
    for table in (Issue, IssueStory, Preferences):
        assert session.scalars(select(table)).all() == []
    assert session.scalars(select(Story)).all() != []  # the shared shelf is untouched


# ── Stories ─────────────────────────────────────────────────────────────────


def test_a_story_needs_a_score_before_it_can_be_sent(session):
    with refused("ready_has_importance"):
        add_story(session, status=StoryStatus.READY, ready_at=SLOT)


def test_a_ready_story_has_a_time(session):
    with refused("ready_has_time"):
        add_story(session, status=StoryStatus.READY, importance=50)


def add_source(session, slug) -> Source:
    source = Source(
        slug=slug, name=slug, kind=SourceKind.LAB, fetcher="rss", url="https://x.test", trust=5
    )
    session.add(source)
    session.flush()
    return source


def test_each_source_stores_a_link_once(session):
    lab, blog = add_source(session, "lab"), add_source(session, "blog")
    session.add(Article(source_id=lab.id, url="https://x.test/a", title="A"))
    session.add(Article(source_id=blog.id, url="https://x.test/a", title="Seen at A"))
    session.flush()
    session.add(Article(source_id=lab.id, url="https://x.test/a", title="A again"))
    with refused("uq_articles_source_id_url"):
        session.flush()


def test_impact_stays_between_1_and_10(session):
    with refused("impact_range"):
        add_story(session, impact=11)


def test_similar_stories_can_be_found(session):
    near, far = [1.0] + [0.0] * 383, [0.0] * 383 + [1.0]
    add_story(session, headline="near", embedding=near)
    add_story(session, headline="far", embedding=far)
    closest = select(Story.headline).order_by(Story.embedding.cosine_distance(near)).limit(1)
    assert session.scalar(closest) == "near"
