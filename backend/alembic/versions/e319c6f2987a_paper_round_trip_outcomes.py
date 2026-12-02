"""Reconcile historical PAPER trade outcomes against both recorded fills."""
import sqlalchemy as sa

from alembic import op

revision = "e319c6f2987a"
down_revision = "d318f9b53c21"
branch_labels = None
depends_on = None


def _reconcile(*, round_trip: bool) -> None:
    # Require both PAPER order links, matching ownership, timestamps and fills.
    # Outcomes without an unambiguous ledger remain available as recorded.
    statement = sa.text("""
        WITH ledger AS (
            SELECT t.id, ef.fee AS entry_fee, xf.fee AS exit_fee, xf.realized AS exit_realized,
                   abs(p.entry_price - nullif(p.stop_loss, 0)) * p.quantity AS risk,
                   count(*) OVER (PARTITION BY t.id) AS matches
            FROM paper_positions p
            JOIN trade_outcomes t ON t.intent_id IS NOT DISTINCT FROM p.intent_id
                AND t.user_id IS NOT DISTINCT FROM p.user_id
                AND t.symbol = p.symbol AND t.position_side = p.position_side
                AND t.opened_at = p.opened_at AND t.closed_at = p.closed_at
            JOIN orders e ON e.id = p.entry_order_id AND e.mode = 'PAPER' AND e.purpose = 'ENTRY'
                AND e.user_id IS NOT DISTINCT FROM p.user_id
            JOIN orders x ON x.id = p.exit_order_id AND x.mode = 'PAPER' AND x.purpose = 'EXIT'
                AND x.user_id IS NOT DISTINCT FROM p.user_id
            CROSS JOIN LATERAL (SELECT sum(commission) AS fee FROM fills WHERE order_id = e.id) ef
            CROSS JOIN LATERAL (
                SELECT sum(commission) AS fee, sum(realized_pnl) AS realized FROM fills WHERE order_id = x.id
            ) xf
            WHERE p.status = 'CLOSED' AND ef.fee IS NOT NULL AND xf.realized IS NOT NULL AND xf.fee IS NOT NULL
        )
        UPDATE trade_outcomes t SET
            pnl_usd = exit_realized - CASE WHEN :round_trip THEN entry_fee ELSE 0 END,
            fee_usd = exit_fee + CASE WHEN :round_trip THEN entry_fee ELSE 0 END,
            r_multiple = (exit_realized + CASE WHEN :round_trip THEN -entry_fee ELSE exit_fee END) / nullif(risk, 0)
        FROM ledger WHERE t.id = ledger.id AND matches = 1
    """).bindparams(sa.bindparam("round_trip", round_trip, literal_execute=True))
    op.execute(statement)


def upgrade() -> None:
    _reconcile(round_trip=True)


def downgrade() -> None:
    _reconcile(round_trip=False)
