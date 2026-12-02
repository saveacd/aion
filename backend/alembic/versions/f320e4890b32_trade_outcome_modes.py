"""Retain execution mode on outcomes, including after the intent is removed."""
import sqlalchemy as sa

from alembic import op

revision = "f320e4890b32"
down_revision = "e319c6f2987a"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("trade_outcomes", sa.Column("mode", sa.String(16), nullable=False, server_default="UNKNOWN"))
    op.execute("""
        WITH evidence AS (
            SELECT t.id, i.mode FROM trade_outcomes t JOIN trade_intents i
                ON i.id = t.intent_id AND i.user_id IS NOT DISTINCT FROM t.user_id AND i.symbol = t.symbol AND i.position_side = t.position_side
            UNION ALL
            SELECT t.id, 'PAPER' FROM trade_outcomes t JOIN paper_positions p
                ON t.user_id IS NOT DISTINCT FROM p.user_id AND t.symbol = p.symbol AND t.position_side = p.position_side
                AND t.opened_at = p.opened_at AND t.closed_at = p.closed_at
            UNION ALL
            SELECT t.id, p.mode FROM trade_outcomes t JOIN live_positions p
                ON t.user_id IS NOT DISTINCT FROM p.user_id AND t.symbol = p.symbol AND t.position_side = p.position_side
                AND t.opened_at = p.opened_at AND t.closed_at = p.closed_at
        ), resolved AS (
            SELECT id, min(mode) AS mode FROM evidence GROUP BY id HAVING count(DISTINCT mode) = 1
        )
        UPDATE trade_outcomes t SET mode = r.mode FROM resolved r
        WHERE t.id = r.id AND r.mode IN ('PAPER','TESTNET','MAINNET')
    """)


def downgrade() -> None:
    op.drop_column("trade_outcomes", "mode")
