"""Allow the full exchange order type in the order and intent ledgers."""

import sqlalchemy as sa

from alembic import op

revision = "bd214e849e35"
down_revision = "f216c17a203b"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table in ("orders", "trade_intents"):
        op.alter_column(table, "order_type", existing_type=sa.String(16), type_=sa.String(32))


def downgrade() -> None:
    for table in ("orders", "trade_intents"):
        op.alter_column(table, "order_type", existing_type=sa.String(32), type_=sa.String(16))
