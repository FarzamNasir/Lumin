"""Matching: when a story became ready, and more of what a reader wants and avoids."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import Vector
from sqlalchemy.dialects import postgresql

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    for name in ("wishes", "interests", "blocked_news_types"):
        op.add_column(
            "preferences",
            sa.Column(
                name, postgresql.ARRAY(sa.Text()), server_default=sa.text("'{}'"), nullable=False
            ),
        )
    op.drop_column("preferences", "embedding")

    op.add_column("stories", sa.Column("ready_at", sa.DateTime(timezone=True), nullable=True))
    # The exact time wasn't kept for older stories. This is the closest one we have.
    op.execute("UPDATE stories SET ready_at = first_seen_at WHERE status = 'ready'")
    op.create_check_constraint(
        op.f("ck_stories_ready_has_time"), "stories", "status <> 'ready' OR ready_at IS NOT NULL"
    )
    op.create_index(op.f("ix_stories_ready_at"), "stories", ["ready_at"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_stories_ready_at"), table_name="stories")
    op.drop_constraint(op.f("ck_stories_ready_has_time"), "stories", type_="check")
    op.drop_column("stories", "ready_at")
    op.add_column("preferences", sa.Column("embedding", Vector(384), nullable=True))
    op.drop_column("preferences", "blocked_news_types")
    op.drop_column("preferences", "interests")
    op.drop_column("preferences", "wishes")
