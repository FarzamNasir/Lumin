"""Database tables.

The newsroom job writes `sources`, `articles` and `stories`. The delivery job
reads stories and writes `issues`. Neither needs to know how the other works.

Rules that must never be broken, such as "one issue per reader per slot", are
database constraints, so a bug or a job running twice can't break them.
"""

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    MetaData,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from lumin.schedule import DELIVERY_HOUR, SUNDAY, Frequency

EMBEDDING_SIZE = 384  # bge-small-en-v1.5


class Base(DeclarativeBase):
    # Fixed names, so migrations can always refer to a constraint.
    metadata = MetaData(
        naming_convention={
            "ix": "ix_%(table_name)s_%(column_0_N_name)s",
            "uq": "uq_%(table_name)s_%(column_0_N_name)s",
            "ck": "ck_%(table_name)s_%(constraint_name)s",
            "fk": "fk_%(table_name)s_%(column_0_name)s",
            "pk": "pk_%(table_name)s",
        }
    )
    type_annotation_map = {
        datetime: DateTime(timezone=True),
        list[str]: ARRAY(Text),
        dict[str, Any]: JSONB,
        str: Text,
    }


def _choice(enum: type[StrEnum]) -> Enum:
    """Store an enum as readable text with a check, which is easy to extend later."""
    return Enum(
        enum,
        native_enum=False,
        create_constraint=True,
        length=20,
        name=enum.__name__.lower(),
        values_callable=lambda members: [member.value for member in members],
    )


def _created_at() -> Mapped[datetime]:
    return mapped_column(server_default=func.now())


def _updated_at() -> Mapped[datetime]:
    return mapped_column(server_default=func.now(), onupdate=func.now())


def _empty_list() -> Mapped[list[str]]:
    return mapped_column(server_default=text("'{}'"), default=list)


# ── Newsroom ────────────────────────────────────────────────────────────────


class SourceKind(StrEnum):
    LAB = "lab"
    JOURNALISM = "journalism"
    EXPERT = "expert"
    RESEARCH = "research"
    VIDEO = "video"
    SIGNAL = "signal"  # what people talk about, used to find trends and never as news


class Source(Base):
    __tablename__ = "sources"
    __table_args__ = (CheckConstraint("trust BETWEEN 1 AND 5", name="trust_range"),)

    id: Mapped[int] = mapped_column(Identity(), primary_key=True)
    slug: Mapped[str] = mapped_column(String(50), unique=True)
    name: Mapped[str]
    kind: Mapped[SourceKind] = mapped_column(_choice(SourceKind))
    fetcher: Mapped[str] = mapped_column(String(20))  # rss, sitemap, youtube and so on
    url: Mapped[str]
    trust: Mapped[int] = mapped_column(SmallInteger)
    enabled: Mapped[bool] = mapped_column(server_default=text("true"))
    last_success_at: Mapped[datetime | None]
    consecutive_failures: Mapped[int] = mapped_column(server_default=text("0"))
    last_error: Mapped[str | None]
    created_at: Mapped[datetime] = _created_at()


class StoryStatus(StrEnum):
    NEW = "new"  # grouped, not summarized yet
    READY = "ready"  # can be sent to readers
    REJECTED = "rejected"  # off topic or too weak


class Story(Base):
    """One real-world event, however many outlets reported it."""

    __tablename__ = "stories"
    __table_args__ = (
        CheckConstraint("impact BETWEEN 1 AND 10", name="impact_range"),
        CheckConstraint("importance BETWEEN 0 AND 100", name="importance_range"),
        CheckConstraint("status <> 'ready' OR importance IS NOT NULL", name="ready_has_importance"),
        CheckConstraint("status <> 'ready' OR ready_at IS NOT NULL", name="ready_has_time"),
        CheckConstraint("revision >= 1", name="revision_positive"),
        Index(None, "status", "first_seen_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    status: Mapped[StoryStatus] = mapped_column(_choice(StoryStatus), server_default="new")
    headline: Mapped[str]
    summary: Mapped[str | None]  # empty when the article text couldn't be read
    why_it_matters: Mapped[str | None]
    summary_attempts: Mapped[int] = mapped_column(SmallInteger, server_default=text("0"))
    url: Mapped[str]  # the best article to link to
    impact: Mapped[int | None] = mapped_column(SmallInteger)  # the AI's judgement, 1 to 10
    importance: Mapped[int | None] = mapped_column(SmallInteger)  # impact plus other signals
    topics: Mapped[list[str]] = _empty_list()
    companies: Mapped[list[str]] = _empty_list()
    news_type: Mapped[str | None] = mapped_column(String(20))
    technical: Mapped[bool | None]
    embedding: Mapped[Any | None] = mapped_column(Vector(EMBEDDING_SIZE))
    # Goes up only for a major development. Readers may then see the story again.
    revision: Mapped[int] = mapped_column(SmallInteger, server_default=text("1"))
    # When Lumin first saw it, or saw its latest major development. Printed dates are often
    # wrong, so we don't rely on them.
    first_seen_at: Mapped[datetime] = _created_at()
    # When readers could first receive it. Issues are chosen by this time.
    ready_at: Mapped[datetime | None] = mapped_column(index=True)
    updated_at: Mapped[datetime] = _updated_at()


class Article(Base):
    __tablename__ = "articles"
    # Per source, because two sources sharing a link is a sign that it matters.
    __table_args__ = (UniqueConstraint("source_id", "url"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("sources.id"))
    story_id: Mapped[int | None] = mapped_column(
        ForeignKey("stories.id", ondelete="SET NULL"), index=True
    )
    # The story's revision when this article joined, so old coverage isn't mixed with new.
    story_revision: Mapped[int] = mapped_column(SmallInteger, server_default=text("1"))
    url: Mapped[str] = mapped_column(index=True)
    title: Mapped[str]
    description: Mapped[str | None]
    body: Mapped[str | None]  # deleted after 30 days
    votes: Mapped[int | None]  # Hacker News points or Hugging Face upvotes
    embedding: Mapped[Any | None] = mapped_column(Vector(EMBEDDING_SIZE))
    published_at: Mapped[datetime | None]  # as printed by the source
    first_seen_at: Mapped[datetime] = mapped_column(server_default=func.now(), index=True)


# ── Readers ─────────────────────────────────────────────────────────────────


class SubscriberStatus(StrEnum):
    PENDING = "pending"  # waiting to confirm their email
    WAITLIST = "waitlist"  # confirmed, but the email plan is full
    ACTIVE = "active"
    UNSUBSCRIBED = "unsubscribed"
    BLOCKED = "blocked"  # the email bounced, or they reported spam


class Subscriber(Base):
    __tablename__ = "subscribers"
    __table_args__ = (
        # Stops "Foo@x.com" and "foo@x.com" becoming two readers.
        CheckConstraint("email = lower(email)", name="email_lowercase"),
        CheckConstraint("weekly_day BETWEEN 0 AND 6", name="weekly_day_range"),
        CheckConstraint("send_hour BETWEEN 0 AND 23", name="send_hour_range"),
        # Someone who left can never be picked up by the delivery job.
        CheckConstraint(
            "(status = 'active') = (next_send_at IS NOT NULL)", name="only_active_is_scheduled"
        ),
        Index(None, "next_send_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    email: Mapped[str] = mapped_column(String(254), unique=True)
    name: Mapped[str] = mapped_column(String(80))
    status: Mapped[SubscriberStatus] = mapped_column(
        _choice(SubscriberStatus), server_default="pending"
    )

    timezone: Mapped[str] = mapped_column(String(64))
    frequency: Mapped[Frequency] = mapped_column(_choice(Frequency))
    weekly_day: Mapped[int] = mapped_column(SmallInteger, server_default=text(str(SUNDAY)))
    send_hour: Mapped[int] = mapped_column(SmallInteger, server_default=text(str(DELIVERY_HOUR)))
    next_send_at: Mapped[datetime | None]
    # When their last issue was prepared, which is where the next one starts.
    covered_until: Mapped[datetime | None]

    # The manage link goes in every email, so it has to be readable here.
    manage_token: Mapped[str] = mapped_column(String(64), unique=True)
    # Only a hash of the confirmation link is stored, and it expires.
    confirm_token_hash: Mapped[str | None] = mapped_column(String(64), unique=True)
    confirm_expires_at: Mapped[datetime | None]
    confirmed_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()


class Preferences(Base):
    __tablename__ = "preferences"
    __table_args__ = (
        CheckConstraint("char_length(wants) <= 1000", name="wants_length"),
        CheckConstraint("char_length(avoids) <= 1000", name="avoids_length"),
    )

    subscriber_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("subscribers.id", ondelete="CASCADE"), primary_key=True
    )
    # In the reader's own words.
    wants: Mapped[str] = mapped_column(server_default="")
    avoids: Mapped[str] = mapped_column(server_default="")
    # What Lumin understood, which the reader can correct.
    wishes: Mapped[list[str]] = _empty_list()  # each thing they asked for, in their own words
    interests: Mapped[list[str]] = _empty_list()  # search phrases for the specific wishes
    topics: Mapped[list[str]] = _empty_list()
    companies: Mapped[list[str]] = _empty_list()
    news_types: Mapped[list[str]] = _empty_list()
    blocked_topics: Mapped[list[str]] = _empty_list()
    blocked_news_types: Mapped[list[str]] = _empty_list()
    blocked_terms: Mapped[list[str]] = _empty_list()  # companies and keywords, matched exactly
    prefers_technical: Mapped[bool | None]  # empty means no preference
    big_news: Mapped[bool] = mapped_column(server_default=text("true"))
    trends: Mapped[bool] = mapped_column(server_default=text("true"))
    # Their words are newer than the settings above, because the AI couldn't read them at once.
    needs_reading: Mapped[bool] = mapped_column(server_default=text("false"))
    updated_at: Mapped[datetime] = _updated_at()


# ── Delivery ────────────────────────────────────────────────────────────────


class IssueStatus(StrEnum):
    BUILDING = "building"
    SCHEDULED = "scheduled"  # handed to Resend, waiting for the slot
    DELIVERED = "delivered"
    SKIPPED = "skipped"  # nothing was good enough, or it was too late
    CANCELLED = "cancelled"
    FAILED = "failed"


class Issue(Base):
    """One email to one reader."""

    __tablename__ = "issues"
    __table_args__ = (
        # One issue per reader per slot, even if the job runs twice.
        UniqueConstraint("subscriber_id", "slot_at"),
        # Lets issue_stories prove that it belongs to the same reader.
        UniqueConstraint("id", "subscriber_id"),
        CheckConstraint("covers_from < covers_until", name="covers_forward"),
        Index(None, "status", "slot_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    subscriber_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("subscribers.id", ondelete="CASCADE")
    )
    status: Mapped[IssueStatus] = mapped_column(_choice(IssueStatus), server_default="building")
    frequency: Mapped[Frequency] = mapped_column(_choice(Frequency))  # as it was at the time
    slot_at: Mapped[datetime]
    covers_from: Mapped[datetime]
    covers_until: Mapped[datetime]
    resend_id: Mapped[str | None] = mapped_column(String(64), unique=True)
    attempts: Mapped[int] = mapped_column(SmallInteger, server_default=text("0"))
    error: Mapped[str | None]
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()


class Section(StrEnum):
    BIG_NEWS = "big_news"
    PERSONAL = "personal"
    TRENDING = "trending"


class IssueStory(Base):
    __tablename__ = "issue_stories"
    __table_args__ = (
        ForeignKeyConstraint(
            ["issue_id", "subscriber_id"],
            ["issues.id", "issues.subscriber_id"],
            ondelete="CASCADE",
        ),
        UniqueConstraint("issue_id", "position"),
        # A reader never gets the same story twice, unless it has a major development.
        UniqueConstraint("subscriber_id", "story_id", "story_revision"),
    )

    issue_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    story_id: Mapped[int] = mapped_column(ForeignKey("stories.id"), primary_key=True)
    subscriber_id: Mapped[uuid.UUID]
    story_revision: Mapped[int] = mapped_column(SmallInteger)
    section: Mapped[Section] = mapped_column(_choice(Section))
    position: Mapped[int] = mapped_column(SmallInteger)
    score: Mapped[int | None] = mapped_column(SmallInteger)
    reason: Mapped[str | None]  # why this story was chosen, shown to the reader


class Verdict(StrEnum):
    MORE = "more"
    LESS = "less"


class Feedback(Base):
    __tablename__ = "feedback"

    subscriber_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("subscribers.id", ondelete="CASCADE"), primary_key=True
    )
    story_id: Mapped[int] = mapped_column(
        ForeignKey("stories.id", ondelete="CASCADE"), primary_key=True
    )
    verdict: Mapped[Verdict] = mapped_column(_choice(Verdict))
    updated_at: Mapped[datetime] = _updated_at()


# ── Operations ──────────────────────────────────────────────────────────────


class Usage(Base):
    """Emails and AI calls used, so Lumin can stop before it hits a limit."""

    __tablename__ = "usage_log"
    __table_args__ = (Index(None, "provider", "occurred_at"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    provider: Mapped[str] = mapped_column(String(20))  # resend or groq
    purpose: Mapped[str] = mapped_column(String(30))  # issue, confirmation, summary and so on
    requests: Mapped[int] = mapped_column(server_default=text("1"))
    input_tokens: Mapped[int] = mapped_column(server_default=text("0"))
    output_tokens: Mapped[int] = mapped_column(server_default=text("0"))
    occurred_at: Mapped[datetime] = _created_at()


class Attempt(Base):
    """One use of something that is limited, such as asking for a confirmation email."""

    __tablename__ = "attempts"
    __table_args__ = (Index(None, "action", "who", "occurred_at"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    action: Mapped[str] = mapped_column(String(20))
    # A scrambled internet or email address, which can't be turned back into the real one.
    who: Mapped[str] = mapped_column(String(64))
    occurred_at: Mapped[datetime] = _created_at()


class JobStatus(StrEnum):
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class JobRun(Base):
    __tablename__ = "job_runs"
    __table_args__ = (Index(None, "job", "started_at"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    job: Mapped[str] = mapped_column(String(30))  # newsroom or delivery
    status: Mapped[JobStatus] = mapped_column(_choice(JobStatus), server_default="running")
    stats: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'"), default=dict)
    error: Mapped[str | None]
    started_at: Mapped[datetime] = _created_at()
    finished_at: Mapped[datetime | None]
