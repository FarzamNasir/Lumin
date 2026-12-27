"""Newsroom: story impact and reasons, and article links that are unique per source."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "articles",
        sa.Column("story_revision", sa.SmallInteger(), server_default=sa.text("1"), nullable=False),
    )
    op.drop_index(op.f("ix_articles_source_id"), table_name="articles")
    op.drop_constraint(op.f("uq_articles_url"), "articles", type_="unique")
    op.create_index(op.f("ix_articles_url"), "articles", ["url"], unique=False)
    op.create_unique_constraint(op.f("uq_articles_source_id_url"), "articles", ["source_id", "url"])
    op.add_column("stories", sa.Column("why_it_matters", sa.Text(), nullable=True))
    op.add_column(
        "stories",
        sa.Column(
            "summary_attempts", sa.SmallInteger(), server_default=sa.text("0"), nullable=False
        ),
    )
    op.add_column("stories", sa.Column("impact", sa.SmallInteger(), nullable=True))
    op.create_check_constraint(
        op.f("ck_stories_impact_range"), "stories", "impact BETWEEN 1 AND 10"
    )


def downgrade() -> None:
    op.drop_column("stories", "impact")
    op.drop_column("stories", "summary_attempts")
    op.drop_column("stories", "why_it_matters")
    op.drop_constraint(op.f("uq_articles_source_id_url"), "articles", type_="unique")
    op.drop_index(op.f("ix_articles_url"), table_name="articles")
    op.create_unique_constraint(
        op.f("uq_articles_url"), "articles", ["url"], postgresql_nulls_not_distinct=False
    )
    op.create_index(op.f("ix_articles_source_id"), "articles", ["source_id"], unique=False)
    op.drop_column("articles", "story_revision")
