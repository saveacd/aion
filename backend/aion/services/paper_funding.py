"""Funding accounting for automatic PAPER observations using the backtest bar-close convention."""

from __future__ import annotations

import datetime as dt
import uuid
from collections import defaultdict
from decimal import Decimal

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from aion.models.market import MarketFundingSettlement
from aion.quant.datasets import INTERVAL_SECONDS


async def load_bar_settlements(db: AsyncSession, symbol: str, candles) -> dict:
    """Map each actual published settlement to at most one final candle."""
    if not candles:
        return {}
    settlements = await db.execute(
        select(MarketFundingSettlement.settled_at, MarketFundingSettlement.rate)
        .where(
            MarketFundingSettlement.symbol == symbol,
            MarketFundingSettlement.settled_at >= candles[0].open_time,
            MarketFundingSettlement.settled_at < candles[-1].close_time,
        )
        .order_by(MarketFundingSettlement.settled_at)
    )
    by_bar = defaultdict(list)
    index = 0
    for ts, rate in settlements:
        while index + 1 < len(candles) and candles[index + 1].open_time <= ts:
            index += 1
        if ts < candles[index].close_time:
            by_bar[candles[index].open_time].append((ts, rate))
    return by_bar


async def settle_late_publications(
    db: AsyncSession,
    session_id: uuid.UUID,
    interval: str,
    last_bar: dt.datetime,
) -> tuple[Decimal, Decimal]:
    """Book previously unseen settlements on processed bars, under the session's row lock."""
    row = (
        await db.execute(
            text("""
        WITH added AS (
            INSERT INTO paper_funding_charges (trade_id, settled_at, rate, reference_price, amount)
            SELECT t.id, f.settled_at, f.rate, c.close,
                   round((CASE WHEN t.side = 'LONG' THEN 1 ELSE -1 END) * t.quantity * c.close * f.rate, 12)
            FROM paper_trade_records t
            JOIN market_funding_settlements f ON f.symbol = t.symbol AND f.settled_at >= t.opened_at
              AND f.settled_at < CAST(:last_bar AS timestamptz) + make_interval(secs => :seconds)
              AND (t.closed_at IS NULL OR f.settled_at < t.closed_at)
            JOIN LATERAL (
                SELECT open_time, close_time, close FROM market_candles
                WHERE symbol = t.symbol AND interval = :interval AND is_final
                  AND open_time <= f.settled_at ORDER BY open_time DESC LIMIT 1
            ) c ON f.settled_at <= c.close_time
            WHERE t.session_id = :sid AND c.open_time <= :last_bar AND t.opened_at <= c.open_time
              AND f.settled_at < c.open_time + make_interval(secs => :seconds)
              AND (t.closed_at IS NULL OR c.open_time < t.closed_at)
              AND NOT EXISTS (SELECT 1 FROM paper_funding_charges p WHERE p.trade_id=t.id AND p.settled_at=f.settled_at)
            ON CONFLICT DO NOTHING RETURNING trade_id, amount
        ), fees AS (
            SELECT trade_id, sum(amount) AS amount FROM added GROUP BY trade_id
        ), booked AS (
            UPDATE paper_trade_records t SET funding_paid=t.funding_paid + fees.amount,
                pnl=CASE WHEN t.status='CLOSED' THEN t.pnl - fees.amount ELSE t.pnl END
            FROM fees WHERE t.id=fees.trade_id RETURNING t.status, fees.amount
        )
        SELECT coalesce(sum(amount) FILTER (WHERE status='CLOSED'),0), coalesce(sum(amount),0) FROM booked
    """),
            {
                "sid": session_id,
                "interval": interval,
                "last_bar": last_bar,
                "seconds": INTERVAL_SECONDS[interval],
            },
        )
    ).one()
    return row[0], row[1]


async def forward_funding_verified(
    db: AsyncSession,
    session_id: uuid.UUID,
    symbol: str,
    first: dt.datetime,
    last: dt.datetime,
) -> bool:
    """Require a bracketed settlement history and receipts for every held funding event."""
    gap = dt.timedelta(hours=8, minutes=2)
    times = (
        await db.scalars(
            select(MarketFundingSettlement.settled_at)
            .where(
                MarketFundingSettlement.symbol == symbol,
                MarketFundingSettlement.settled_at.between(
                    first - gap, min(last + gap, dt.datetime.now(dt.UTC))
                ),
            )
            .order_by(MarketFundingSettlement.settled_at)
        )
    ).all()
    if not times or times[0] > first or times[-1] < last:
        return False
    if any(b - a > gap for a, b in zip(times, times[1:], strict=False)):
        return False
    missing = await db.scalar(
        text("""
        SELECT EXISTS (
            SELECT 1 FROM paper_trade_records t
            JOIN market_funding_settlements f ON f.symbol=t.symbol AND f.settled_at >= t.opened_at
                                             AND f.settled_at < t.closed_at
            WHERE t.session_id=:sid AND t.status='CLOSED' AND t.opened_at >= :first AND t.closed_at <= :last
              AND NOT EXISTS (SELECT 1 FROM paper_funding_charges p WHERE p.trade_id=t.id AND p.settled_at=f.settled_at)
        )
    """),
        {"sid": session_id, "first": first, "last": last},
    )
    return not missing
