"""The newsroom job. Runs every few hours, one stage at a time.

Each stage saves its work before the next one starts. If something fails, the
next run continues from there, so nothing is lost and nothing is done twice.
"""

import logging
from collections import defaultdict
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import httpx
import numpy as np
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from lumin.db.models import (
    Article,
    JobRun,
    JobStatus,
    Source,
    SourceKind,
    Story,
    StoryStatus,
    Usage,
)
from lumin.db.usage import record_usage
from lumin.llm import LLM, LLMUnavailable, UnusableAnswer
from lumin.logs import safe_error
from lumin.newsroom import editor, grouping, scoring
from lumin.newsroom.fetchers import BODY_CHARS, Found, Request, find_articles, hacker_news_votes
from lumin.newsroom.sources import sync_sources
from lumin.newsroom.web import article_text, fetch, new_client

log = logging.getLogger(__name__)

JOB = "newsroom"

# How long a story can still gain coverage, votes or a new development.
ACTIVE = timedelta(days=5)
KEEP_TEXT = timedelta(days=30)
# A development this soon is just the rest of the same news.
MIN_AGE_FOR_REVISION = timedelta(hours=12)

# Groq's free tier allows 100 calls and 200,000 tokens a day. The rest is for issues.
MAX_CALLS_PER_RUN = 14
MAX_CALLS_PER_DAY = 55
MAX_TOKENS_PER_DAY = 130_000
MAX_SUMMARY_CALLS = 5
MAX_SUMMARY_ATTEMPTS = 2
MIN_IMPACT = 3  # anything less is too minor for any reader

FETCH_THREADS = 8
MIN_DESCRIPTION_CHARS = 250

# Which article to link to when several report the same story.
KIND_ORDER = {
    SourceKind.LAB: 0,
    SourceKind.RESEARCH: 1,
    SourceKind.JOURNALISM: 1,
    SourceKind.EXPERT: 2,
    SourceKind.VIDEO: 3,
    SourceKind.SIGNAL: 4,
}

SessionFactory = Callable[[], Session]


class AlreadyRunning(Exception):
    """Another run started recently and hasn't finished."""


class JobFailed(Exception):
    """The run finished, but too much went wrong to ignore."""


def run(
    sessions: SessionFactory,
    llm: LLM,
    *,
    client: httpx.Client | None = None,
    now: datetime | None = None,
) -> dict[str, int]:
    now = now or datetime.now(UTC)
    client = client or new_client()
    run_id = _start(sessions, now)
    stats: dict[str, int] = {}
    error: str | None = None
    try:
        with sessions() as session, session.begin():
            sync_sources(session)
        stats |= collect(sessions, client, now)
        stats |= add_votes(sessions, client, now)

        limit_ai(sessions, llm, now)
        had_allowance = llm.calls_left > 0
        stats |= group(sessions, llm, now)
        stats |= judge(sessions, llm, now)
        rescore(sessions, now)
        stats |= summarize(sessions, llm, client, now)
        embed_stories(sessions)
        forget_old_text(sessions, now)

        if stats["sources_failed"] > stats["sources_ok"]:
            raise JobFailed("most sources failed")
        if stats["waiting"] and had_allowance and not llm.used:
            raise JobFailed("the AI did no work, but stories are waiting")
    except BaseException as problem:
        error = str(problem) if isinstance(problem, JobFailed) else safe_error(problem)
        raise
    finally:
        _finish(sessions, run_id, llm, stats, error)
    return stats


def _start(sessions: SessionFactory, now: datetime) -> int:
    with sessions() as session, session.begin():
        busy = session.scalar(
            select(JobRun.id).where(
                JobRun.job == JOB,
                JobRun.status == JobStatus.RUNNING,
                JobRun.started_at > now - timedelta(minutes=30),
            )
        )
        if busy:
            raise AlreadyRunning
        job_run = JobRun(job=JOB, started_at=now)
        session.add(job_run)
        session.flush()
        return job_run.id


def _finish(
    sessions: SessionFactory, run_id: int, llm: LLM, stats: dict[str, int], error: str | None
) -> None:
    stats["ai_calls"] = len(llm.used)
    stats["ai_tokens"] = sum(use.input + use.output for use in llm.used)
    with sessions() as session, session.begin():
        record_usage(session, llm)
        session.execute(
            update(JobRun)
            .where(JobRun.id == run_id)
            .values(
                status=JobStatus.FAILED if error else JobStatus.SUCCEEDED,
                stats=stats,
                error=error,
                finished_at=func.now(),
            )
        )


# ── Collecting ──────────────────────────────────────────────────────────────


def collect(sessions: SessionFactory, client: httpx.Client, now: datetime) -> dict[str, int]:
    """Read every source. One broken source never affects the others."""
    with sessions() as session:
        sources = list(session.scalars(select(Source).where(Source.enabled)))
        known: dict[int, set[str]] = defaultdict(set)
        rows = select(Article.source_id, Article.url).where(Article.first_seen_at > now - KEEP_TEXT)
        for source_id, url in session.execute(rows):
            known[source_id].add(url)

    def read(source: Source) -> tuple[list[Found], str | None]:
        request = Request(client, source.url, now, known[source.id])
        try:
            return find_articles(source.fetcher, request), None
        except Exception as problem:  # any kind of broken page
            return [], safe_error(problem)

    with ThreadPoolExecutor(FETCH_THREADS) as threads:
        results = list(threads.map(read, sources))

    added = failed = 0
    with sessions() as session, session.begin():
        for source, (found, problem) in zip(sources, results, strict=True):
            row = session.get_one(Source, source.id)
            if problem:
                failed += 1
                row.consecutive_failures += 1
                row.last_error = problem
                log.warning(
                    "%s failed (%s), %s in a row", source.name, problem, row.consecutive_failures
                )
                continue
            row.consecutive_failures, row.last_error, row.last_success_at = 0, None, now
            fresh = [item for item in found if item.url not in known[source.id]]
            added += _save(session, source.id, fresh, now)
            for item in found:
                if item.votes is not None:
                    session.execute(
                        update(Article)
                        .where(Article.source_id == source.id, Article.url == item.url)
                        .values(votes=item.votes)
                    )
    log.info("Collected %s new articles, %s of %s sources failed", added, failed, len(sources))
    return {"articles": added, "sources_ok": len(sources) - failed, "sources_failed": failed}


def _save(session: Session, source_id: int, found: Sequence[Found], now: datetime) -> int:
    if not found:
        return 0
    vectors = grouping.embed([f"{item.title}. {item.description[:250]}" for item in found])
    rows = [
        {
            "source_id": source_id,
            "url": item.url,
            "title": item.title[:500],
            "description": item.description or None,
            "body": item.body,
            "votes": item.votes,
            "published_at": item.published_at,
            "first_seen_at": now,
            "embedding": vector.tolist(),
        }
        for item, vector in zip(found, vectors, strict=True)
    ]
    saved = session.execute(
        insert(Article).values(rows).on_conflict_do_nothing().returning(Article.id)
    )
    return len(saved.all())


def add_votes(sessions: SessionFactory, client: httpx.Client, now: datetime) -> dict[str, int]:
    """Votes only adjust the score, so the run carries on without them."""
    try:
        votes = hacker_news_votes(client, now)
    except (httpx.HTTPError, KeyError, ValueError) as problem:
        log.warning("Hacker News failed (%s)", safe_error(problem))
        return {"voted": 0}
    voted = 0
    with sessions() as session, session.begin():
        recent = session.scalars(select(Article).where(Article.first_seen_at > now - ACTIVE))
        for article in recent:
            if points := votes.get(article.url):
                article.votes = max(points, article.votes or 0)
                voted += 1
    return {"voted": voted}


# ── Grouping ────────────────────────────────────────────────────────────────


def limit_ai(sessions: SessionFactory, llm: LLM, now: datetime) -> None:
    """Leave enough of the daily AI allowance for readers' issues."""
    with sessions() as session:
        calls, tokens = session.execute(
            select(
                func.coalesce(func.sum(Usage.requests), 0),
                func.coalesce(func.sum(Usage.input_tokens + Usage.output_tokens), 0),
            ).where(
                Usage.provider == "groq",
                Usage.purpose.in_(["grouping", "triage", "summary"]),
                Usage.occurred_at > now - timedelta(days=1),
            )
        ).one()
    allowed = 0 if tokens >= MAX_TOKENS_PER_DAY else MAX_CALLS_PER_DAY - calls
    llm.calls_left = max(0, min(llm.calls_left, allowed))
    log.info("AI calls available for this run: %s", llm.calls_left)


def group(sessions: SessionFactory, llm: LLM, now: datetime) -> dict[str, int]:
    """Attach each new article to a story, or start a new one."""
    with sessions() as session:
        rows = session.execute(
            select(Article, Source.name)
            .join(Source)
            .where(Article.first_seen_at > now - ACTIVE, Article.embedding.is_not(None))
            .order_by(Article.published_at.nulls_last(), Article.id)
        ).all()
    items = [_as_item(article, name) for article, name in rows]
    new = [item for item in items if item.story_id is None]
    recent = [item for item in items if item.story_id is not None]
    if not new:
        return {"new_stories": 0, "joined": 0, "developments": 0}

    result = grouping.find_matches(new, recent, llm)
    matches = {match.article_id: match for match in result.matches}
    undecided = set(result.undecided)
    story_of = {item.id: item.story_id for item in recent}
    created = joined = developments = 0

    with sessions() as session, session.begin():
        for item in new:
            match = matches.get(item.id)
            target = story_of.get(match.matches_article_id) if match else None
            if item.id in undecided or (match and target is None):
                continue  # waits for the next run
            if target is None:
                story = Story(headline=item.title, url=item.url, first_seen_at=now)
                session.add(story)
                session.flush()
                session.refresh(story)  # loads the defaults that the database filled in
                created += 1
            else:
                story = session.get_one(Story, target)
                joined += 1
                if match.relation is grouping.Relation.NEW_DEVELOPMENT and _reopen(
                    story, item, now
                ):
                    developments += 1
                elif story.status is StoryStatus.REJECTED:
                    story.status = StoryStatus.NEW  # more coverage earns a second look
            story_of[item.id] = story.id
            session.execute(
                update(Article)
                .where(Article.id == item.id)
                .values(story_id=story.id, story_revision=story.revision)
            )
    log.info("%s new stories, %s articles joined existing ones", created, joined)
    return {"new_stories": created, "joined": joined, "developments": developments}


def _as_item(article: Article, source_name: str) -> grouping.Item:
    return grouping.Item(
        id=article.id,
        source_id=article.source_id,
        source=source_name,
        url=article.url,
        title=article.title,
        description=article.description or "",
        embedding=np.asarray(article.embedding, dtype=np.float32),
        story_id=article.story_id,
    )


def _reopen(story: Story, item: grouping.Item, now: datetime) -> bool:
    """A major development makes a story new again, so readers may see it a second time."""
    if story.status is not StoryStatus.READY or story.first_seen_at > now - MIN_AGE_FOR_REVISION:
        return False
    story.revision += 1
    story.status = StoryStatus.NEW
    story.headline, story.url = item.title, item.url
    story.summary = story.why_it_matters = story.embedding = None
    story.summary_attempts = 0
    story.first_seen_at = now
    return True


# ── Judging and scoring ─────────────────────────────────────────────────────


def judge(sessions: SessionFactory, llm: LLM, now: datetime) -> dict[str, int]:
    """Ask the AI what each new story is about and how much it matters."""
    with sessions() as session:
        stories = list(
            session.scalars(
                select(Story).where(
                    Story.status == StoryStatus.NEW, Story.first_seen_at > now - ACTIVE
                )
            )
        )
        coverage = _coverage(session, stories)
    # If the AI allowance runs out, the most promising stories have been judged.
    stories.sort(
        key=lambda story: (
            len({source.id for _, source in coverage[story.id]}),
            max((source.trust for _, source in coverage[story.id]), default=0),
        ),
        reverse=True,
    )

    ready = rejected = 0
    size = editor.STORIES_PER_TRIAGE
    batches = [stories[start : start + size] for start in range(0, len(stories), size)]
    while batches:
        batch = batches.pop(0)
        try:
            judgements = editor.judge([_draft(story, coverage[story.id]) for story in batch], llm)
        except UnusableAnswer:
            # Usually one story confuses the AI. Smaller batches save the others.
            if len(batch) > 1:
                half = len(batch) // 2
                batches += [batch[:half], batch[half:]]
            continue
        except LLMUnavailable as problem:
            log.warning("Judging stopped early: %s", problem)
            break
        with sessions() as session, session.begin():
            for story_id, judgement in judgements.items():
                story = session.get_one(Story, story_id)
                keep = _apply(story, judgement, coverage[story_id], now)
                ready, rejected = ready + keep, rejected + (not keep)
    log.info("Judged %s stories: %s kept, %s rejected", ready + rejected, ready, rejected)
    return {"ready": ready, "rejected": rejected, "waiting": len(stories) - ready - rejected}


def _apply(
    story: Story,
    judgement: editor.Judgement,
    coverage: Sequence[tuple[Article, Source]],
    now: datetime,
) -> bool:
    story.impact = judgement.impact
    story.news_type = judgement.news_type
    story.topics = judgement.topics
    story.companies = judgement.companies
    story.technical = judgement.technical
    story.importance = scoring.importance(judgement.impact, _reports(coverage))
    if story.summary is None:
        story.headline, story.url = coverage[0][0].title, coverage[0][0].url
    keep = (
        judgement.about_ai
        and judgement.impact >= MIN_IMPACT
        and judgement.news_type not in editor.REJECTED_TYPES
    )
    story.status = StoryStatus.READY if keep else StoryStatus.REJECTED
    story.ready_at = now if keep else None
    return keep


def rescore(sessions: SessionFactory, now: datetime) -> None:
    """Coverage and votes keep arriving after a story is first judged."""
    with sessions() as session, session.begin():
        stories = session.scalars(
            select(Story).where(
                Story.status == StoryStatus.READY, Story.first_seen_at > now - ACTIVE
            )
        ).all()
        coverage = _coverage(session, stories)
        for story in stories:
            story.importance = scoring.importance(story.impact, _reports(coverage[story.id]))


def _coverage(
    session: Session, stories: Sequence[Story]
) -> dict[int, list[tuple[Article, Source]]]:
    """The articles about each story's latest development, best one first."""
    coverage: dict[int, list[tuple[Article, Source]]] = defaultdict(list)
    rows = session.execute(
        select(Article, Source)
        .join(Source)
        .join(Story, Article.story_id == Story.id)
        .where(
            Story.id.in_([story.id for story in stories]),
            Article.story_revision == Story.revision,
        )
    )
    for article, source in rows:
        coverage[article.story_id].append((article, source))
    for articles in coverage.values():
        articles.sort(
            key=lambda pair: (KIND_ORDER[pair[1].kind], -pair[1].trust, pair[0].first_seen_at)
        )
    return coverage


def _reports(coverage: Sequence[tuple[Article, Source]]) -> list[scoring.Report]:
    return [
        scoring.Report(source.slug, source.kind, source.trust, article.votes)
        for article, source in coverage
    ]


def _draft(
    story: Story,
    coverage: Sequence[tuple[Article, Source]],
    read: tuple[Article, str] | None = None,
) -> editor.Draft:
    main, body = read or (coverage[0][0], "")
    labs = [source.name for _, source in coverage if source.kind is SourceKind.LAB]
    outlets = [source.name for _, source in coverage if source.kind is not SourceKind.LAB]
    return editor.Draft(
        id=story.id,
        title=main.title,
        description=main.description or "",
        body=body,
        labs=tuple(dict.fromkeys(labs)),
        outlets=tuple(dict.fromkeys(outlets)),
    )


# ── Summarizing ─────────────────────────────────────────────────────────────


def summarize(
    sessions: SessionFactory, llm: LLM, client: httpx.Client, now: datetime
) -> dict[str, int]:
    """Write summaries for the most important stories that don't have one."""
    limit = min(MAX_SUMMARY_CALLS, llm.calls_left) * editor.STORIES_PER_SUMMARY
    with sessions() as session:
        stories = list(
            session.scalars(
                select(Story)
                .where(
                    Story.status == StoryStatus.READY,
                    Story.summary.is_(None),
                    Story.importance >= scoring.WORTH_SUMMARIZING,
                    Story.summary_attempts < MAX_SUMMARY_ATTEMPTS,
                    Story.updated_at > now - ACTIVE,
                )
                .order_by(Story.importance.desc(), Story.id)
                .limit(limit)
            )
        )
        coverage = _coverage(session, stories)
    if not stories:
        return {"summarized": 0, "unreadable": 0}

    with ThreadPoolExecutor(FETCH_THREADS) as threads:
        texts = list(threads.map(lambda story: _read(client, coverage[story.id]), stories))

    readable: list[tuple[Story, tuple[Article, str]]] = []
    with sessions() as session, session.begin():
        for story, text in zip(stories, texts, strict=True):
            row = session.get_one(Story, story.id)
            if text is None:
                row.summary_attempts += 1
                continue
            article, body = text
            session.execute(update(Article).where(Article.id == article.id).values(body=body))
            readable.append((story, text))

    written = 0
    for start in range(0, len(readable), editor.STORIES_PER_SUMMARY):
        batch = readable[start : start + editor.STORIES_PER_SUMMARY]
        drafts = [_draft(story, coverage[story.id], text) for story, text in batch]
        try:
            summaries = editor.summarize(drafts, llm)
        except UnusableAnswer:
            summaries = {}
        except LLMUnavailable as problem:
            log.warning("Summarizing stopped early: %s", problem)
            break
        with sessions() as session, session.begin():
            for draft_story, (article, _) in batch:
                story = session.get_one(Story, draft_story.id)
                story.summary_attempts += 1
                if summary := summaries.get(story.id):
                    story.headline = summary.headline
                    story.summary = summary.summary
                    story.why_it_matters = summary.why_it_matters or None
                    story.url = article.url  # the page that the summary is based on
                    story.embedding = None
                    written += 1
    log.info("Wrote %s summaries, %s stories unreadable", written, len(stories) - len(readable))
    return {"summarized": written, "unreadable": len(stories) - len(readable)}


def _read(
    client: httpx.Client, coverage: Sequence[tuple[Article, Source]]
) -> tuple[Article, str] | None:
    """The first article about a story whose text can be read."""
    for article, source in coverage:
        if article.body:
            return article, article.body
        if source.kind is SourceKind.VIDEO:
            continue
        try:
            text = article_text(fetch(client, article.url, attempts=2))
        except Exception as problem:  # paywalls, blocks and broken pages of every kind
            log.info("Could not read %s article (%s)", source.name, safe_error(problem))
            continue
        if text:
            return article, text[:BODY_CHARS]
    for article, _ in coverage:
        if len(article.description or "") >= MIN_DESCRIPTION_CHARS:
            return article, article.description
    return None


def embed_stories(sessions: SessionFactory) -> None:
    """Prepare stories for matching with what readers asked for."""
    with sessions() as session, session.begin():
        stories = session.scalars(
            select(Story).where(Story.status == StoryStatus.READY, Story.embedding.is_(None))
        ).all()
        coverage = _coverage(session, stories)
        texts = []
        for story in stories:
            articles = coverage[story.id]
            description = articles[0][0].description if articles else None
            texts.append(f"{story.headline}. {story.summary or description or ''}")
        for story, vector in zip(stories, grouping.embed(texts), strict=True):
            story.embedding = vector.tolist()


def forget_old_text(sessions: SessionFactory, now: datetime) -> None:
    """Keep the database small, and don't store other people's articles forever."""
    with sessions() as session, session.begin():
        session.execute(
            update(Article)
            .where(Article.first_seen_at < now - KEEP_TEXT, Article.embedding.is_not(None))
            .values(body=None, embedding=None)
        )
