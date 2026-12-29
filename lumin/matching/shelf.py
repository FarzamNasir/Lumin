"""Reads the stories that one reader could receive."""

import uuid
from collections import defaultdict
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import numpy as np
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from lumin.db.models import EMBEDDING_SIZE, Article, IssueStory, Source, Story, StoryStatus
from lumin.newsroom.scoring import BIG_NEWS
from lumin.topics import TREND

# A story can become big news hours after it first appeared, when more outlets report
# it. Looking back further for those means a reader still gets it in their next issue.
BIG_NEWS_LOOKBACK = timedelta(days=2)
# A subject that people talk about stays current for longer than a day's news.
TREND_LOOKBACK = timedelta(days=3)


@dataclass(frozen=True)
class Candidate:
    """A story, with everything needed to decide whether a reader should get it."""

    id: int
    headline: str
    url: str
    importance: int
    ready_at: datetime
    embedding: np.ndarray = field(repr=False)
    revision: int = 1
    summary: str = ""
    why_it_matters: str = ""
    topics: tuple[str, ...] = ()
    companies: tuple[str, ...] = ()
    news_type: str = ""
    technical: bool = False
    sources: tuple[str, ...] = ()
    original_titles: tuple[str, ...] = ()

    @property
    def is_big(self) -> bool:
        return self.importance >= BIG_NEWS


def already_sent(session: Session, subscriber_id: uuid.UUID) -> set[tuple[int, int]]:
    rows = select(IssueStory.story_id, IssueStory.story_revision).where(
        IssueStory.subscriber_id == subscriber_id
    )
    return {(story_id, revision) for story_id, revision in session.execute(rows)}


def load_candidates(
    session: Session,
    covers_from: datetime,
    covers_until: datetime,
    sent: Collection[tuple[int, int]] = frozenset(),
) -> list[Candidate]:
    """Stories that became ready in this period, except those the reader already got."""
    stories = session.scalars(
        select(Story).where(
            Story.status == StoryStatus.READY,
            Story.news_type.is_distinct_from(TREND),
            Story.embedding.is_not(None),
            Story.ready_at <= covers_until,
            or_(
                Story.ready_at > covers_from,
                and_(
                    Story.importance >= BIG_NEWS,
                    Story.ready_at > covers_from - BIG_NEWS_LOOKBACK,
                ),
            ),
        )
    ).all()
    return _with_coverage(session, [s for s in stories if (s.id, s.revision) not in sent])


def load_trends(
    session: Session,
    covers_from: datetime,
    covers_until: datetime,
    sent: Collection[tuple[int, int]] = frozenset(),
) -> list[Candidate]:
    """What people in AI have been talking about, except what the reader already got."""
    trends = session.scalars(
        select(Story)
        .where(
            Story.status == StoryStatus.READY,
            Story.news_type == TREND,
            Story.embedding.is_not(None),
            Story.ready_at <= covers_until,
            Story.ready_at > min(covers_from, covers_until - TREND_LOOKBACK),
        )
        .order_by(Story.importance.desc(), Story.ready_at.desc(), Story.id)
    ).all()
    return _with_coverage(session, [t for t in trends if (t.id, t.revision) not in sent])


def load_stories(session: Session, story_ids: Collection[int]) -> list[Candidate]:
    """These stories as they are now."""
    stories = session.scalars(select(Story).where(Story.id.in_(story_ids)))
    return _with_coverage(session, stories.all())


def _with_coverage(session: Session, stories: Sequence[Story]) -> list[Candidate]:
    coverage: dict[int, list[tuple[str, str]]] = defaultdict(list)
    rows = select(Article.story_id, Source.name, Article.title).join(Source)
    in_stories = Article.story_id.in_([story.id for story in stories])
    for story_id, source, title in session.execute(rows.where(in_stories).order_by(Article.id)):
        coverage[story_id].append((source, title))

    return [
        Candidate(
            id=story.id,
            revision=story.revision,
            headline=story.headline,
            url=story.url,
            summary=story.summary or "",
            why_it_matters=story.why_it_matters or "",
            importance=story.importance,
            topics=tuple(story.topics),
            companies=tuple(story.companies),
            news_type=story.news_type or "",
            technical=bool(story.technical),
            ready_at=story.ready_at,
            # Empty for a moment while the newsroom rewrites a story.
            embedding=np.asarray(
                story.embedding if story.embedding is not None else np.zeros(EMBEDDING_SIZE),
                dtype=np.float32,
            ),
            sources=tuple(dict.fromkeys(source for source, _ in coverage[story.id])),
            original_titles=tuple(title for _, title in coverage[story.id]),
        )
        for story in stories
    ]
