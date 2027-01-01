"""Takes back an issue that waits at Resend for its reader's delivery time."""

import uuid

from lumin.db.models import Issue, IssueStatus
from lumin.db.runs import SessionFactory
from lumin.delivery.mailer import Mailer
from lumin.readers import release_stories


def cancel_issue(sessions: SessionFactory, mailer: Mailer, issue_id: uuid.UUID) -> bool:
    """Returns False if it is too late. Raises MailerUnavailable if Resend can't be reached."""
    with sessions() as session, session.begin():
        issue = session.get(Issue, issue_id)
        if issue is None or issue.resend_id is None or not mailer.cancel(issue.resend_id):
            return False
        issue.status = IssueStatus.CANCELLED
        release_stories(session, issue)
        return True
