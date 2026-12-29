"""The delivery job. Runs every hour and prepares every issue due in the next few hours.

Each issue goes to Resend with an exact delivery time, so a late or skipped run doesn't
make the email late. One reader's problem never affects the others: their issue stays
unfinished, and the next run tries again.

An issue can never go out twice. The database allows one issue per reader and slot, and
each issue has its own key, which makes Resend ignore repeated requests.
"""

import logging
import uuid
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta

import httpx
from sqlalchemy import exists, func, select
from sqlalchemy.orm import Session

from lumin.db.models import (
    Issue,
    IssueStatus,
    IssueStory,
    Section,
    Story,
    StoryStatus,
    Subscriber,
    SubscriberStatus,
    Usage,
)
from lumin.db.runs import JobFailed, SessionFactory, finish_run, start_run
from lumin.delivery.mailer import (
    AlreadyAccepted,
    Email,
    Mailer,
    MailerUnavailable,
    QuotaReached,
    Rejected,
)
from lumin.delivery.render import IssueContent, Item, render, render_quiet_note
from lumin.llm import LLM, LLMUnavailable, UnusableAnswer
from lumin.logs import safe_error
from lumin.matching.blocking import is_blocked
from lumin.matching.picker import Period, Pick, pick
from lumin.matching.shelf import already_sent, load_candidates, load_stories, load_trends
from lumin.newsroom.job import embed_stories, summarize
from lumin.newsroom.web import new_client
from lumin.readers import profile_of, release_stories, schedule_of, stop
from lumin.schedule import (
    Frequency,
    coverage_start,
    is_too_late,
    next_slot,
    personal_story_limit,
)
from lumin.topics import TREND

log = logging.getLogger(__name__)

JOB = "delivery"

# Issues are prepared this long before they are due.
PREPARE_AHEAD = timedelta(hours=3)
# With more time left than this, an issue waits for the AI instead of going without it.
LAST_CHANCE = timedelta(minutes=75)
# Closer than this, it is simply sent now.
SEND_NOW = timedelta(minutes=2)

# The AI allows about three issues a minute. After this long, send what is ready.
TIME_TO_PREPARE = timedelta(minutes=12)

MAX_ATTEMPTS = 8
# Resend's free plan allows 100 emails a day and 3,000 a month. The rest is for
# confirmation emails.
MAX_EMAILS_PER_DAY = 90
MAX_EMAILS_PER_MONTH = 2_850

# After this many issues in a row without a good story, a note explains the silence.
QUIET_ISSUES = 3

# Resend's last word on an email, and what it means.
ARRIVED = {"delivered", "opened", "clicked"}
UNREACHABLE = {"bounced", "complained", "suppressed"}

TOO_LATE = "too late"
NOTHING_GOOD = "nothing good enough"
NOTHING_CLEAR = "nothing clear enough without the AI"
KEEPS_FAILING = "failed too many times"


def run(
    sessions: SessionFactory,
    llm: LLM,
    mailer: Mailer,
    base_url: str,
    *,
    client: httpx.Client | None = None,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> dict[str, int]:
    return _Delivery(sessions, llm, mailer, base_url.rstrip("/"), client, clock).run()


class _Delivery:
    def __init__(
        self,
        sessions: SessionFactory,
        llm: LLM,
        mailer: Mailer,
        base_url: str,
        client: httpx.Client | None,
        clock: Callable[[], datetime],
    ) -> None:
        self.sessions, self.llm, self.mailer = sessions, llm, mailer
        self.base_url, self.client, self.clock = base_url, client, clock
        self.now = clock()
        self.stats = dict.fromkeys(
            ("due", "sent", "quiet", "late", "waiting", "failed", "cancelled", "bounced"), 0
        )

    def run(self) -> dict[str, int]:
        run_id = start_run(self.sessions, JOB, self.now)
        error: str | None = None
        try:
            self._follow_up()
            self._cancel_unwanted()
            self._deliver_due()
            if self.stats["failed"] and not self.stats["sent"]:
                raise JobFailed("no issue could be sent")
        except BaseException as problem:
            error = str(problem) if isinstance(problem, JobFailed) else safe_error(problem)
            raise
        finally:
            finish_run(self.sessions, run_id, self.llm, self.stats, error)
        return self.stats

    # ── Earlier issues ──────────────────────────────────────────────────────

    def _follow_up(self) -> None:
        """Ask Resend what happened to issues that should have arrived by now."""
        with self.sessions() as session:
            sent = session.execute(
                select(Issue.id, Issue.resend_id)
                .where(
                    Issue.status == IssueStatus.SCHEDULED,
                    Issue.resend_id.is_not(None),
                    Issue.slot_at < self.now - timedelta(minutes=10),
                    Issue.slot_at > self.now - timedelta(days=3),
                )
                .order_by(Issue.slot_at)
                .limit(150)
            ).all()
        for issue_id, resend_id in sent:
            try:
                event = self.mailer.last_event(resend_id)
            except Rejected as problem:
                log.warning("Issue %s: no news from Resend (%s)", issue_id, problem)
                continue
            except MailerUnavailable as problem:
                log.warning("Could not check earlier issues: %s", problem)
                return
            with self.sessions() as session, session.begin():
                issue = session.get_one(Issue, issue_id)
                if event in ARRIVED:
                    issue.status = IssueStatus.DELIVERED
                elif event in UNREACHABLE:
                    issue.status, issue.error = IssueStatus.FAILED, event
                    reader = session.get_one(Subscriber, issue.subscriber_id)
                    stop(session, reader, SubscriberStatus.BLOCKED)
                    self.stats["bounced"] += 1
                    log.info("Issue %s: %s, so this reader gets no more email", issue_id, event)
                elif event in ("failed", "canceled"):
                    issue.status, issue.error = IssueStatus.FAILED, event
                    release_stories(session, issue)

    def _cancel_unwanted(self) -> None:
        """Take back issues whose reader has left or changed their schedule."""
        with self.sessions() as session, session.begin():
            unfinished = session.scalars(
                select(Issue)
                .join(Subscriber)
                .where(
                    Issue.status == IssueStatus.BUILDING,
                    Subscriber.next_send_at.is_distinct_from(Issue.slot_at),
                )
            )
            for issue in unfinished:
                issue.status = IssueStatus.CANCELLED
                release_stories(session, issue)
            leaving = session.scalars(
                select(Issue.id)
                .join(Subscriber)
                .where(
                    Issue.status == IssueStatus.SCHEDULED,
                    Issue.slot_at > self.now,
                    Subscriber.status != SubscriberStatus.ACTIVE,
                )
            ).all()
        for issue_id in leaving:
            self._cancel(issue_id)

    def _cancel(self, issue_id: uuid.UUID) -> None:
        with self.sessions() as session, session.begin():
            issue = session.get_one(Issue, issue_id)
            if issue.resend_id is None:
                return
            try:
                cancelled = self.mailer.cancel(issue.resend_id)
            except MailerUnavailable as problem:
                log.warning("Issue %s could not be cancelled yet: %s", issue_id, problem)
                return
            if cancelled:
                issue.status = IssueStatus.CANCELLED
                release_stories(session, issue)
                self.stats["cancelled"] += 1

    # ── Issues that are due ─────────────────────────────────────────────────

    def _deliver_due(self) -> None:
        with self.sessions() as session:
            due = session.scalars(
                select(Subscriber.id)
                .where(
                    Subscriber.status == SubscriberStatus.ACTIVE,
                    Subscriber.next_send_at <= self.now + PREPARE_AHEAD,
                )
                .order_by(Subscriber.next_send_at, Subscriber.id)
            ).all()
            newest = session.scalar(
                select(func.max(Story.ready_at)).where(
                    Story.status == StoryStatus.READY, Story.news_type.is_distinct_from(TREND)
                )
            )
        self.stats["due"] = len(due)
        if due and (newest is None or newest < self.now - timedelta(days=1)):
            log.warning("The newsroom has produced nothing for over a day")

        prepared = []
        for place, reader_id in enumerate(due):
            if self.clock() - self.now > TIME_TO_PREPARE:
                self.stats["waiting"] += len(due) - place
                log.info("Out of time, so the next run prepares the other %s", len(due) - place)
                break
            if issue_id := self._prepare(reader_id):
                prepared.append(issue_id)
        self._write_missing_summaries(prepared)
        for place, issue_id in enumerate(prepared):
            try:
                self._send(issue_id)
            except MailerUnavailable as problem:
                # Nobody's email works now, so leave the rest for the next run.
                self.stats["waiting"] += len(prepared) - place
                log.warning("Stopped sending: %s", problem)
                if not isinstance(problem, QuotaReached):
                    self.stats["failed"] += 1
                return
            except Exception as problem:
                self._note_failure(issue_id, problem)

    def _prepare(self, reader_id: uuid.UUID) -> uuid.UUID | None:
        """Choose the stories for a reader's issue. Returns it if it is ready to be sent."""
        issue_id = None
        try:
            issue_id = self._open_issue(reader_id)
            if issue_id:
                return issue_id if self._choose(issue_id) else None
        except (LLMUnavailable, UnusableAnswer):
            self.stats["waiting"] += 1
            log.info("Issue %s waits for the AI", issue_id)
        except Exception as problem:
            self._note_failure(issue_id, problem)
        return None

    def _open_issue(self, reader_id: uuid.UUID) -> uuid.UUID | None:
        """Start this reader's issue, or continue the one that an earlier run started."""
        with self.sessions() as session, session.begin():
            reader = session.get_one(Subscriber, reader_id, with_for_update=True)
            slot = reader.next_send_at
            if slot is None or slot > self.now + PREPARE_AHEAD:
                return None  # they left or changed their schedule a moment ago
            schedule = schedule_of(reader)
            issue = session.scalar(
                select(Issue).where(Issue.subscriber_id == reader.id, Issue.slot_at == slot)
            )
            if issue is None:
                start = coverage_start(schedule, slot, reader.covered_until)
                issue = Issue(
                    subscriber_id=reader.id,
                    frequency=reader.frequency,
                    slot_at=slot,
                    covers_from=min(start, self.now - timedelta(hours=1)),
                    covers_until=self.now,
                )
                session.add(issue)
                session.flush()
            elif issue.status is not IssueStatus.BUILDING:
                # They left and came back on the same day. The next slot is a fresh start.
                reader.next_send_at = next_slot(schedule, self.now, slot)
                return None
            if is_too_late(schedule, slot, self.now):
                self._close(session, issue, IssueStatus.SKIPPED, TOO_LATE)
                self.stats["late"] += 1
                return None
            if issue.attempts >= MAX_ATTEMPTS:
                self._close(session, issue, IssueStatus.FAILED, KEEPS_FAILING)
                log.error("Issue %s: %s", issue.id, KEEPS_FAILING)
                return None
            return issue.id

    def _choose(self, issue_id: uuid.UUID) -> bool:
        with self.sessions() as session:
            issue = session.get_one(Issue, issue_id)
            if session.scalar(select(exists().where(IssueStory.issue_id == issue_id))):
                return True  # chosen by an earlier run that couldn't send it
            reader = session.get_one(Subscriber, issue.subscriber_id)
            profile, schedule = profile_of(session, reader), schedule_of(reader)
            covers_until = self.now  # a later attempt includes the newest stories too
            sent = already_sent(session, reader.id)
            stories = load_candidates(session, issue.covers_from, covers_until, sent)
            trends = load_trends(session, issue.covers_from, covers_until, sent)
        period = Period(
            issue.covers_from,
            covers_until,
            personal_story_limit(schedule, issue.slot_at),
            weekly=schedule.frequency is Frequency.WEEKLY,
        )
        nothing = NOTHING_GOOD
        try:
            picks = pick(stories, profile, period, self.llm, trends, must_use_ai=True)
        except (LLMUnavailable, UnusableAnswer) as problem:
            if issue.slot_at - self.now > LAST_CHANCE:
                raise
            log.warning("Issue %s: chosen without the AI (%s)", issue_id, type(problem).__name__)
            picks, nothing = pick(stories, profile, period, None, trends), NOTHING_CLEAR

        with self.sessions() as session, session.begin():
            issue = session.get_one(Issue, issue_id)
            issue.covers_until = covers_until
            if picks:
                self._save_picks(session, issue, picks)
                return True
            if nothing == NOTHING_GOOD and self._note_is_due(session, issue):
                return True
            self._close(session, issue, IssueStatus.SKIPPED, nothing)
            self.stats["quiet"] += 1
            return False

    @staticmethod
    def _save_picks(session: Session, issue: Issue, picks: Sequence[Pick]) -> None:
        for position, chosen in enumerate(picks, 1):
            session.add(
                IssueStory(
                    issue_id=issue.id,
                    subscriber_id=issue.subscriber_id,
                    story_id=chosen.story.id,
                    story_revision=chosen.story.revision,
                    section=chosen.section,
                    position=position,
                    score=chosen.score,
                    reason=chosen.reason,
                )
            )

    def _note_is_due(self, session: Session, issue: Issue) -> bool:
        """Whether to explain the silence: once, after several issues without a story."""
        earlier = session.execute(
            select(Issue.status, Issue.error)
            .where(Issue.subscriber_id == issue.subscriber_id, Issue.slot_at < issue.slot_at)
            .order_by(Issue.slot_at.desc())
            .limit(QUIET_ISSUES)
        ).all()
        quiet = 1
        for status, error in earlier:
            if status is IssueStatus.SKIPPED and error == NOTHING_GOOD:
                quiet += 1
            else:
                break
        return quiet == QUIET_ISSUES and not self._last_email_was_a_note(session, issue)

    @staticmethod
    def _last_email_was_a_note(session: Session, issue: Issue) -> bool:
        last = session.scalar(
            select(Issue.id)
            .where(
                Issue.subscriber_id == issue.subscriber_id,
                Issue.status.in_([IssueStatus.SCHEDULED, IssueStatus.DELIVERED]),
            )
            .order_by(Issue.slot_at.desc())
            .limit(1)
        )
        if last is None:
            return False
        return not session.scalar(select(exists().where(IssueStory.issue_id == last)))

    def _write_missing_summaries(self, issue_ids: Sequence[uuid.UUID]) -> None:
        """Chosen stories deserve a summary, even if the newsroom hasn't reached them yet."""
        with self.sessions() as session:
            missing = set(
                session.scalars(
                    select(Story.id)
                    .join(IssueStory)
                    .where(IssueStory.issue_id.in_(issue_ids), Story.summary.is_(None))
                )
            )
        if not missing or not self.llm.calls_left:
            return
        try:
            client = self.client or new_client()
            summarize(self.sessions, self.llm, client, self.now, only=missing)
            embed_stories(self.sessions)
        except Exception as problem:  # the original headline and link are still fine
            log.warning("Could not write the missing summaries (%s)", safe_error(problem))

    # ── Sending ─────────────────────────────────────────────────────────────

    def _send(self, issue_id: uuid.UUID) -> None:
        with self.sessions() as session, session.begin():
            issue = session.get_one(Issue, issue_id)
            reader = session.get_one(Subscriber, issue.subscriber_id, with_for_update=True)
            if reader.next_send_at != issue.slot_at:
                return  # they left or changed their schedule a moment ago
            self._check_allowance(session, issue.slot_at)
            had_stories = session.scalar(select(exists().where(IssueStory.issue_id == issue_id)))
            content = self._content(session, issue, reader)
            has_stories = bool(content.personal or content.big)
            if had_stories and not has_stories:
                self._close(session, issue, IssueStatus.SKIPPED, NOTHING_GOOD)
                self.stats["quiet"] += 1
                return
            email = render(content) if has_stories else render_quiet_note(content)
            slot = issue.slot_at

        # Not inside a transaction, so a slow request never holds a lock. If this process
        # stops right after sending, the next run repeats the request with the same key.
        resend_id = self._hand_over(issue_id, email, slot)

        with self.sessions() as session, session.begin():
            issue = session.get_one(Issue, issue_id)
            reader = session.get_one(Subscriber, issue.subscriber_id, with_for_update=True)
            issue.status, issue.resend_id, issue.error = IssueStatus.SCHEDULED, resend_id, None
            session.add(Usage(provider="resend", purpose="issue"))
            if has_stories:
                reader.covered_until = issue.covers_until
            if reader.next_send_at == slot:
                reader.next_send_at = next_slot(schedule_of(reader), self.clock(), slot)
            left = reader.status is not SubscriberStatus.ACTIVE
        self.stats["sent"] += 1
        if left:
            self._cancel(issue_id)

    def _hand_over(self, issue_id: uuid.UUID, email: Email, slot: datetime) -> str | None:
        send_at = slot if slot - self.clock() > SEND_NOW else None
        try:
            return self.mailer.send(email, key=f"issue/{issue_id}", send_at=send_at)
        except AlreadyAccepted:
            # An earlier attempt got through, but its answer was lost.
            log.info("Issue %s had already been accepted", issue_id)
            return None

    def _content(self, session: Session, issue: Issue, reader: Subscriber) -> IssueContent:
        """The issue as it will be sent, checked against the block list one last time.

        The check matters because a summary written after the stories were chosen can
        mention something that the original article's title didn't.
        """
        profile = profile_of(session, reader)
        rows = session.scalars(
            select(IssueStory).where(IssueStory.issue_id == issue.id).order_by(IssueStory.position)
        ).all()
        stories = {story.id: story for story in load_stories(session, [r.story_id for r in rows])}
        items: dict[Section, list[Item]] = {section: [] for section in Section}
        for row in rows:
            story = stories.get(row.story_id)
            if story is None or is_blocked(story, profile):
                session.delete(row)
                continue
            items[row.section].append(
                Item(
                    headline=story.headline,
                    url=story.url,
                    summary=story.summary,
                    why_it_matters=story.why_it_matters,
                    reason=row.reason or "",
                )
            )
        return IssueContent(
            to=reader.email,
            name=reader.name,
            day=schedule_of(reader).local_day(issue.slot_at),
            frequency=reader.frequency,
            personal=items[Section.PERSONAL],
            big=items[Section.BIG_NEWS],
            trending=items[Section.TRENDING],
            manage_url=f"{self.base_url}/manage/{reader.manage_token}",
            unsubscribe_url=f"{self.base_url}/unsubscribe/{reader.manage_token}",
        )

    def _check_allowance(self, session: Session, slot: datetime) -> None:
        """Stay inside Resend's limits, which follow UTC days and months."""
        clock = self.clock()
        today = clock.replace(hour=0, minute=0, second=0, microsecond=0)
        used = select(func.coalesce(func.sum(Usage.requests), 0)).where(Usage.provider == "resend")
        slot_day = slot.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        arriving = select(func.count()).where(
            Issue.status.in_([IssueStatus.SCHEDULED, IssueStatus.DELIVERED]),
            Issue.slot_at >= slot_day,
            Issue.slot_at < slot_day + timedelta(days=1),
        )
        # Issues can be handed over the day before they arrive, so both days have to fit.
        if (
            session.scalar(used.where(Usage.occurred_at >= today)) >= MAX_EMAILS_PER_DAY
            or session.scalar(arriving) >= MAX_EMAILS_PER_DAY
        ):
            raise QuotaReached("the day's emails are used up")
        month = session.scalar(used.where(Usage.occurred_at >= today.replace(day=1)))
        if month >= MAX_EMAILS_PER_MONTH:
            raise QuotaReached("the month's emails are used up")

    # ── Endings ─────────────────────────────────────────────────────────────

    def _close(
        self, session: Session, issue: Issue, status: IssueStatus, reason: str | None
    ) -> None:
        """End an issue without sending it, and move the reader on to their next one.

        `covered_until` stays as it is, so the next issue covers this period too.
        """
        issue.status, issue.error = status, reason
        release_stories(session, issue)
        reader = session.get_one(Subscriber, issue.subscriber_id)
        if reader.next_send_at == issue.slot_at:
            reader.next_send_at = next_slot(schedule_of(reader), self.now, issue.slot_at)

    def _note_failure(self, issue_id: uuid.UUID | None, problem: Exception) -> None:
        self.stats["failed"] += 1
        reason = str(problem) if isinstance(problem, Rejected) else safe_error(problem)
        log.error("Issue %s failed: %s", issue_id, reason)
        if issue_id is None:
            return
        with self.sessions() as session, session.begin():
            issue = session.get_one(Issue, issue_id)
            issue.attempts += 1
            issue.error = reason
