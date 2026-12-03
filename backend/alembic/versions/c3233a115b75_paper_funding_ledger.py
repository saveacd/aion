"""Track each published funding charge credited or debited to a PAPER observation."""

import sqlalchemy as sa

from alembic import op

revision = "c3233a115b75"
down_revision = "b322cd879aca"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "paper_trade_records",
        sa.Column("funding_paid", sa.Numeric(38, 12), nullable=False, server_default="0"),
    )
    op.create_table(
        "paper_funding_charges",
        sa.Column(
            "trade_id",
            sa.Uuid(),
            sa.ForeignKey("paper_trade_records.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("settled_at", sa.DateTime(timezone=True), primary_key=True),
        sa.Column("rate", sa.Numeric(38, 12), nullable=False),
        sa.Column("reference_price", sa.Numeric(38, 12), nullable=False),
        sa.Column("amount", sa.Numeric(38, 12), nullable=False),
    )


def downgrade() -> None:
    # Restore the old fee-only accounting before removing settlement evidence.
    op.execute("""
        UPDATE paper_strategy_sessions s SET
          current_cash=s.current_cash+f.closed_cost,
          metrics=(s.metrics - 'funding_paid') || jsonb_build_object(
            'realized_pnl',(coalesce((s.metrics->>'realized_pnl')::numeric,0)+f.closed_cost)::text,
            'unrealized_pnl',(coalesce((s.metrics->>'unrealized_pnl')::numeric,0)+f.open_cost)::text,
            'equity',(coalesce((s.metrics->>'equity')::numeric,s.current_cash)+f.closed_cost+f.open_cost)::text)
        FROM (SELECT session_id, coalesce(sum(funding_paid) FILTER (WHERE status='CLOSED'),0) AS closed_cost,
                     coalesce(sum(funding_paid) FILTER (WHERE status='OPEN'),0) AS open_cost
              FROM paper_trade_records WHERE funding_paid <> 0 GROUP BY session_id) f WHERE s.id=f.session_id
    """)
    op.execute(
        "UPDATE paper_trade_records SET pnl=pnl+funding_paid WHERE status='CLOSED' AND funding_paid<>0"
    )
    op.drop_table("paper_funding_charges")
    op.drop_column("paper_trade_records", "funding_paid")
