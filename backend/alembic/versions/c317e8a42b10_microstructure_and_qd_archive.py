"""Add microstructure/derivatives history tables and Quality-Diversity archive."""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

from alembic import op

revision = "c317e8a42b10"
down_revision = "bd214e849e35"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "market_orderbook_snapshots",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("symbol", sa.String(32), nullable=False),
        sa.Column("captured_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("best_bid", sa.Numeric(38, 12), nullable=False),
        sa.Column("best_ask", sa.Numeric(38, 12), nullable=False),
        sa.Column("spread_bps", sa.Numeric(20, 8), nullable=False),
        sa.Column("bid_depth_usd", sa.Numeric(38, 12), nullable=False),
        sa.Column("ask_depth_usd", sa.Numeric(38, 12), nullable=False),
        sa.Column("imbalance_ratio", sa.Numeric(20, 8), nullable=False),
        sa.Column("bids", JSONB(), nullable=False),
        sa.Column("asks", JSONB(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index(
        "ix_market_orderbook_symbol_ts",
        "market_orderbook_snapshots",
        ["symbol", "captured_at"],
    )

    op.create_table(
        "market_agg_trades",
        sa.Column("symbol", sa.String(32), primary_key=True),
        sa.Column("agg_trade_id", sa.BigInteger(), primary_key=True),
        sa.Column("price", sa.Numeric(38, 12), nullable=False),
        sa.Column("quantity", sa.Numeric(38, 12), nullable=False),
        sa.Column("quote_quantity", sa.Numeric(38, 12), nullable=False),
        sa.Column("is_buyer_maker", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("traded_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_market_agg_trades_symbol_ts", "market_agg_trades", ["symbol", "traded_at"])

    op.create_table(
        "market_liquidations",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("symbol", sa.String(32), nullable=False),
        sa.Column("side", sa.String(8), nullable=False),
        sa.Column("price", sa.Numeric(38, 12), nullable=False),
        sa.Column("quantity", sa.Numeric(38, 12), nullable=False),
        sa.Column("notional_usd", sa.Numeric(38, 12), nullable=False),
        sa.Column("event_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint(
            "symbol", "side", "event_time", "price", "quantity", name="uq_market_liquidation_print"
        ),
    )
    op.create_index("ix_market_liquidations_symbol_ts", "market_liquidations", ["symbol", "event_time"])

    op.create_table(
        "market_long_short_ratios",
        sa.Column("symbol", sa.String(32), primary_key=True),
        sa.Column("period", sa.String(8), primary_key=True),
        sa.Column("captured_at", sa.DateTime(timezone=True), primary_key=True),
        sa.Column("long_short_ratio", sa.Numeric(20, 8), nullable=False),
        sa.Column("long_account", sa.Numeric(20, 8), nullable=True),
        sa.Column("short_account", sa.Numeric(20, 8), nullable=True),
        sa.Column("taker_buy_sell_ratio", sa.Numeric(20, 8), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )

    op.create_table(
        "factor_qd_archive",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "user_id",
            UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=True,
            index=True,
        ),
        sa.Column("symbol", sa.String(32), nullable=False),
        sa.Column("interval", sa.String(8), nullable=False),
        sa.Column("economic_mechanism", sa.String(48), nullable=False),
        sa.Column("primary_regime", sa.String(24), nullable=False, server_default="ALL"),
        sa.Column("horizon_bucket", sa.String(16), nullable=False, server_default="medium"),
        sa.Column("ast_fingerprint", sa.String(32), nullable=False),
        sa.Column("expression", JSONB(), nullable=False),
        sa.Column("quality_score", sa.Numeric(16, 8), nullable=False),
        sa.Column("novelty_score", sa.Numeric(16, 8), nullable=False),
        sa.Column("rank_ic", sa.Numeric(16, 8), nullable=False),
        sa.Column("net_return", sa.Numeric(16, 8), nullable=False),
        sa.Column(
            "factor_id",
            UUID(as_uuid=True),
            sa.ForeignKey("factor_records.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("details", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint(
            "user_id",
            "symbol",
            "interval",
            "economic_mechanism",
            "primary_regime",
            "horizon_bucket",
            name="uq_factor_qd_niche",
        ),
    )
    op.create_index("ix_factor_qd_symbol_quality", "factor_qd_archive", ["symbol", "quality_score"])


def downgrade() -> None:
    op.drop_index("ix_factor_qd_symbol_quality", table_name="factor_qd_archive")
    op.drop_table("factor_qd_archive")
    op.drop_table("market_long_short_ratios")
    op.drop_index("ix_market_liquidations_symbol_ts", table_name="market_liquidations")
    op.drop_table("market_liquidations")
    op.drop_index("ix_market_agg_trades_symbol_ts", table_name="market_agg_trades")
    op.drop_table("market_agg_trades")
    op.drop_index("ix_market_orderbook_symbol_ts", table_name="market_orderbook_snapshots")
    op.drop_table("market_orderbook_snapshots")
