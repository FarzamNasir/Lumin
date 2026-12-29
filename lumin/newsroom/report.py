"""A readable view of the shelf, for checking the quality by eye."""

from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from lumin.db.models import Article, JobRun, Source, Story, StoryStatus
from lumin.matching.shelf import TREND_LOOKBACK
from lumin.newsroom.scoring import BIG_NEWS
from lumin.topics import TREND


def shelf(session: Session, now: datetime, days: int = 2, limit: int = 40) -> str:
    """The best recent stories as Markdown."""
    since = now - timedelta(days=days)
    stories = session.execute(
        select(Story, func.array_agg(Source.name.distinct()))
        .join(Article, Article.story_id == Story.id)
        .join(Source)
        .where(
            Story.status == StoryStatus.READY,
            Story.news_type.is_distinct_from(TREND),
            Story.first_seen_at > since,
        )
        .group_by(Story.id)
        .order_by(Story.importance.desc(), Story.id)
        .limit(limit)
    ).all()
    counts = dict(
        session.execute(
            select(Story.status, func.count())
            .where(Story.first_seen_at > since, Story.news_type.is_distinct_from(TREND))
            .group_by(Story.status)
        ).all()
    )
    lines = [
        f"# Lumin shelf, last {days} days",
        "",
        f"{counts.get(StoryStatus.READY, 0)} stories ready, "
        f"{counts.get(StoryStatus.REJECTED, 0)} rejected, "
        f"{counts.get(StoryStatus.NEW, 0)} waiting.",
        "",
    ]
    for story, sources in stories:
        star = "⭐ " if story.importance >= BIG_NEWS else ""
        lines += [
            f"### {star}{story.importance} · [{_escape(story.headline)}]({_link(story.url)})",
            "",
        ]
        if story.summary:
            lines += [_escape(story.summary), ""]
            if story.why_it_matters:
                lines += [f"**Why it matters:** {_escape(story.why_it_matters)}", ""]
        else:
            lines += ["*Original headline, no summary.*", ""]
        topics = ", ".join(story.topics)
        lines += [f"<sub>{', '.join(sources)} · {story.news_type} · {topics}</sub>", ""]
    return "\n".join(lines + _trends(session, now) + _health(session))


def _trends(session: Session, now: datetime) -> list[str]:
    trends = session.execute(
        select(Story, func.array_agg(Source.name.distinct()))
        .join(Article, Article.story_id == Story.id)
        .join(Source)
        .where(Story.news_type == TREND, Story.first_seen_at > now - TREND_LOOKBACK)
        .group_by(Story.id)
        .order_by(Story.first_seen_at.desc(), Story.importance.desc(), Story.id)
    ).all()
    lines = ["---", "", "## Trending in AI", ""] if trends else []
    for trend, places in trends:
        lines += [
            f"### [{_escape(trend.headline)}]({_link(trend.url)})",
            "",
            _escape(trend.summary or ""),
            "",
            f"**Why now:** {_escape(trend.why_it_matters or '')}",
            "",
            f"<sub>{', '.join(places)}</sub>",
            "",
        ]
    return lines


def _health(session: Session) -> list[str]:
    last = session.scalar(select(JobRun).order_by(JobRun.started_at.desc()).limit(1))
    lines = ["---", "", "## Last run", ""]
    if last:
        lines += [f"{last.status}: " + ", ".join(f"{k} {v}" for k, v in last.stats.items()), ""]
    failing = session.scalars(
        select(Source).where(Source.enabled, Source.consecutive_failures > 0).order_by(Source.name)
    ).all()
    for source in failing:
        lines.append(
            f"- {source.name}: {source.last_error}, {source.consecutive_failures} in a row"
        )
    return lines


def _link(url: str) -> str:
    """Brackets in an address would end a Markdown link early."""
    return url.replace("(", "%28").replace(")", "%29").replace(" ", "%20")


def _escape(text: str) -> str:
    """Headlines come from other websites, so don't let them add formatting or links."""
    for character in "\\`*_[]<>|":
        text = text.replace(character, f"\\{character}" if character not in "<>" else "")
    return text
