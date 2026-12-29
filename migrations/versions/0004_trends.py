"""Trends: a third section in an issue, for subjects that people in AI are talking about."""

from collections.abc import Sequence

from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NAME = "ck_issue_stories_section"


def upgrade() -> None:
    op.drop_constraint(op.f(NAME), "issue_stories", type_="check")
    op.create_check_constraint(
        op.f(NAME), "issue_stories", "section IN ('big_news', 'personal', 'trending')"
    )


def downgrade() -> None:
    op.execute("DELETE FROM issue_stories WHERE section = 'trending'")
    op.drop_constraint(op.f(NAME), "issue_stories", type_="check")
    op.create_check_constraint(op.f(NAME), "issue_stories", "section IN ('big_news', 'personal')")
