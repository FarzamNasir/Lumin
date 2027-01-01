"""The website: a switch for trends, descriptions the AI still has to read, and rate limits."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    for name, default in (("trends", "true"), ("needs_reading", "false")):
        op.add_column(
            "preferences",
            sa.Column(name, sa.Boolean(), server_default=sa.text(default), nullable=False),
        )
    op.create_table(
        "attempts",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("action", sa.String(length=20), nullable=False),
        sa.Column("who", sa.String(length=64), nullable=False),
        sa.Column(
            "occurred_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_attempts")),
    )
    op.create_index(
        op.f("ix_attempts_action_who_occurred_at"),
        "attempts",
        ["action", "who", "occurred_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_table("attempts")
    op.drop_column("preferences", "needs_reading")
    op.drop_column("preferences", "trends")
