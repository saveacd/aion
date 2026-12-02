"""Persist the strategy version actually supplied to the decision model."""
import sqlalchemy as sa

from alembic import op

revision = "a321b7840df1"
down_revision = "f320e4890b32"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table in ("trade_intents", "trade_outcomes"):
        op.add_column(table, sa.Column("strategy_version_id", sa.Uuid(), nullable=True))


def downgrade() -> None:
    for table in ("trade_outcomes", "trade_intents"):
        op.drop_column(table, "strategy_version_id")
