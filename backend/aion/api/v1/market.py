"""Market data endpoints backed by persisted snapshots and candles."""

from __future__ import annotations

import datetime as dt
from typing import Annotated, Any

from fastapi import APIRouter, Path, Query
from pydantic import Field
from sqlalchemy import select

from aion.api.deps import CurrentUser, DbSession, SettingsDep
from aion.models.base import utcnow
from aion.models.market import (
    DerivativesSnapshot,
    MarketCandle,
    MarketSymbol,
)
from aion.quant.datasets import INTERVAL_SECONDS
from aion.schemas.common import AionModel
from aion.schemas.market import (
    CandleOut,
    CandleSeries,
    DerivativesOut,
    SymbolInfo,
    TickerOut,
)
from aion.services.market_stream import fetch_live_klines, recent_market_events
from aion.services.trading_tools import get_market_snapshot

router = APIRouter(prefix="/market", tags=["market"])

INTERVAL_PATTERN = r"^(1m|3m|5m|15m|30m|1h|2h|4h|6h|8h|12h|1d|3d|1w)$"
SYMBOL_PATTERN = r"^[A-Za-z0-9]{3,32}$"




class SymbolList(AionModel):
    items: list[SymbolInfo] = Field(default_factory=list)
    total: int = 0


class TickerResponse(AionModel):
    has_data: bool
    symbol: str
    ticker: TickerOut | None = None


class DerivativesResponse(AionModel):
    has_data: bool
    symbol: str
    derivatives: DerivativesOut | None = None


def _normalize(symbol: str) -> str:
    return symbol.strip().upper()


@router.get("/symbols", response_model=SymbolList)
async def symbols(
    db: DbSession,
    user: CurrentUser,
    allowed_only: bool = True,
) -> SymbolList:
    stmt = select(MarketSymbol).order_by(MarketSymbol.symbol)
    if allowed_only:
        stmt = stmt.where(MarketSymbol.is_allowed.is_(True))
    rows = (await db.execute(stmt)).scalars().all()
    return SymbolList(items=[SymbolInfo.model_validate(row) for row in rows], total=len(rows))


@router.get("/candles", response_model=CandleSeries)
async def candles(
    db: DbSession,
    settings: SettingsDep,
    user: CurrentUser,
    symbol: Annotated[str, Query(pattern=SYMBOL_PATTERN)],
    interval: Annotated[str, Query(pattern=INTERVAL_PATTERN)] = "15m",
    limit: Annotated[int, Query(ge=1, le=1000)] = 200,
) -> CandleSeries:
    normalized = _normalize(symbol)
    stmt = (
        select(MarketCandle)
        .where(MarketCandle.symbol == normalized, MarketCandle.interval == interval)
        .order_by(MarketCandle.open_time.desc())
        .limit(limit)
    )
    rows = list((await db.execute(stmt)).scalars().all())
    rows.reverse()

    out = [CandleOut.model_validate(row) for row in rows]
    merged_live = await _append_live_bar(out, normalized, interval, limit)
    return CandleSeries(
        symbol=normalized,
        interval=interval,
        candles=out,
        stale=False if merged_live else _candles_stale(out, interval, settings),
    )


async def _append_live_bar(
    out: list[CandleOut], symbol: str, interval: str, limit: int
) -> bool:
    """Append Binance's forming bar when it is newer than the stored history."""
    bars = await fetch_live_klines(symbol, interval=interval, limit=2, timeout_seconds=3.0)
    if not bars:
        return False
    last = bars[-1]
    try:
        open_time = dt.datetime.fromisoformat(last["t"])
    except (KeyError, TypeError, ValueError):
        return False
    if out and open_time <= out[-1].open_time:
        return False
    close_time = open_time + dt.timedelta(
        seconds=INTERVAL_SECONDS[interval]
    ) - dt.timedelta(milliseconds=1)
    out.append(
        CandleOut(
            open_time=open_time,
            close_time=close_time,
            open=last["o"],
            high=last["h"],
            low=last["l"],
            close=last["c"],
            volume=last["v"],
            quote_volume="0",
            is_final=False,
        )
    )
    del out[:-limit]
    return True


def _candles_stale(
    out: list[CandleOut], interval: str, settings: Any
) -> bool:
    """Staleness is relative to the bar close, not its open.

    Ingestion persists only finalized bars, so the newest bar can be one whole
    interval old even when the feed is healthy.
    """
    if not out:
        return True
    seconds = INTERVAL_SECONDS[interval]
    last_open = out[-1].open_time
    age = (utcnow() - last_open).total_seconds()
    return age > seconds + settings.market_stale_seconds


@router.get("/live")
async def live_prices(user: CurrentUser) -> dict[str, Any]:
    """In-memory 1-second ticker feed (Binance public WebSocket)."""
    from aion.services.market_stream import all_prices

    return {
        "server_time": dt.datetime.now(dt.UTC).isoformat(),
        "items": all_prices(),
    }


@router.get("/events/{symbol}")
async def live_events(user: CurrentUser, symbol: Annotated[str, Path(pattern=SYMBOL_PATTERN)]) -> dict[str, Any]:
    return {"symbol": symbol.upper(), "events": recent_market_events(symbol)}


@router.get("/research")
async def market_research(user: CurrentUser, settings: SettingsDep) -> dict[str, Any]:
    from aion.services.market_research import read_research, research_symbols

    items = []
    for symbol in research_symbols(settings):
        snapshot = await read_research(symbol)
        if snapshot is None:
            items.append({"symbol": symbol, "available": False})
            continue
        inputs = snapshot["inputs"]
        items.append({
            "symbol": symbol,
            "available": True,
            "version": snapshot["version"],
            "as_of": snapshot["as_of"],
            "interval": inputs["interval"],
            "market": inputs["market"],
            "derivatives": inputs["derivatives"],
            "conclusions": snapshot["conclusions"],
        })
    return {"items": items}


@router.get("/snapshot/{symbol}", response_model=TickerResponse)
async def snapshot(
    db: DbSession,
    settings: SettingsDep,
    user: CurrentUser,
    symbol: Annotated[str, Path(pattern=SYMBOL_PATTERN)],
) -> TickerResponse:
    normalized = _normalize(symbol)
    ticker = await get_market_snapshot(db, settings, normalized)
    return TickerResponse(has_data=ticker is not None, symbol=normalized, ticker=ticker)


@router.get("/derivatives/{symbol}", response_model=DerivativesResponse)
async def derivatives(
    db: DbSession,
    user: CurrentUser,
    symbol: Annotated[str, Path(pattern=SYMBOL_PATTERN)],
) -> DerivativesResponse:
    normalized = _normalize(symbol)
    stmt = (
        select(DerivativesSnapshot)
        .where(DerivativesSnapshot.symbol == normalized)
        .order_by(DerivativesSnapshot.captured_at.desc())
        .limit(1)
    )
    row = (await db.execute(stmt)).scalar_one_or_none()
    if row is None:
        return DerivativesResponse(has_data=False, symbol=normalized, derivatives=None)

    data_available: dict[str, Any] = {}
    for key, value in (row.data_available or {}).items():
        data_available[str(key)] = bool(value)

    return DerivativesResponse(
        has_data=True,
        symbol=normalized,
        derivatives=DerivativesOut(
            symbol=row.symbol,
            funding_rate=row.funding_rate,
            funding_rate_avg_8h=row.funding_rate_avg_8h,
            open_interest=row.open_interest,
            open_interest_change_pct=row.open_interest_change_pct,
            long_short_ratio=row.long_short_ratio,
            taker_buy_sell_ratio=row.taker_buy_sell_ratio,
            basis_pct=row.basis_pct,
            data_available=data_available,
            captured_at=row.captured_at,
        ),
    )


@router.get("/microstructure/{symbol}")
async def microstructure_history(
    db: DbSession,
    user: CurrentUser,
    symbol: Annotated[str, Path(pattern=SYMBOL_PATTERN)],
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> dict[str, Any]:
    """Return archived order-book depth snapshots, aggTrades imbalance,
    liquidations, and long/short ratio series for research & observability.
    """
    from aion.models.market import (
        MarketAggTrade,
        MarketLiquidation,
        MarketLongShortRatio,
        MarketOrderBookSnapshot,
    )

    normalized = _normalize(symbol)
    books = (
        await db.execute(
            select(MarketOrderBookSnapshot)
            .where(MarketOrderBookSnapshot.symbol == normalized)
            .order_by(MarketOrderBookSnapshot.captured_at.desc())
            .limit(limit)
        )
    ).scalars().all()
    trades = (
        await db.execute(
            select(MarketAggTrade)
            .where(MarketAggTrade.symbol == normalized)
            .order_by(MarketAggTrade.traded_at.desc())
            .limit(limit)
        )
    ).scalars().all()
    liqs = (
        await db.execute(
            select(MarketLiquidation)
            .where(MarketLiquidation.symbol == normalized)
            .order_by(MarketLiquidation.event_time.desc())
            .limit(limit)
        )
    ).scalars().all()
    ratios = (
        await db.execute(
            select(MarketLongShortRatio)
            .where(MarketLongShortRatio.symbol == normalized)
            .order_by(MarketLongShortRatio.captured_at.desc())
            .limit(limit)
        )
    ).scalars().all()

    taker_buy_quote = sum((float(t.quote_quantity) for t in trades if not t.is_buyer_maker), 0.0)
    taker_sell_quote = sum((float(t.quote_quantity) for t in trades if t.is_buyer_maker), 0.0)
    total_flow = taker_buy_quote + taker_sell_quote

    return {
        "symbol": normalized,
        "orderbook_snapshots": [
            {
                "captured_at": b.captured_at,
                "best_bid": str(b.best_bid),
                "best_ask": str(b.best_ask),
                "spread_bps": str(b.spread_bps),
                "bid_depth_usd": str(b.bid_depth_usd),
                "ask_depth_usd": str(b.ask_depth_usd),
                "imbalance_ratio": str(b.imbalance_ratio),
            }
            for b in books
        ],
        "agg_trades_summary": {
            "sample_count": len(trades),
            "taker_buy_quote_usd": round(taker_buy_quote, 2),
            "taker_sell_quote_usd": round(taker_sell_quote, 2),
            "net_flow_imbalance": round((taker_buy_quote - taker_sell_quote) / total_flow, 6)
            if total_flow > 0
            else 0.0,
        },
        "liquidations": [
            {
                "event_time": item.event_time,
                "side": item.side,
                "price": str(item.price),
                "quantity": str(item.quantity),
                "notional_usd": str(item.notional_usd),
            }
            for item in liqs
        ],
        "long_short_ratios": [
            {
                "captured_at": r.captured_at,
                "period": r.period,
                "long_short_ratio": str(r.long_short_ratio),
                "taker_buy_sell_ratio": str(r.taker_buy_sell_ratio)
                if r.taker_buy_sell_ratio is not None
                else None,
            }
            for r in ratios
        ],
    }


@router.get("/quality/{symbol}")
async def market_data_quality(
    db: DbSession,
    settings: SettingsDep,
    user: CurrentUser,
    symbol: Annotated[str, Path(pattern=SYMBOL_PATTERN)],
    interval: Annotated[str, Query(pattern=INTERVAL_PATTERN)] = "15m",
) -> dict[str, Any]:
    """Return unified market data quality scorecard and clock-skew status."""
    from sqlalchemy import func

    from aion.models.market import (
        MarketAggTrade,
        MarketLiquidation,
        MarketLongShortRatio,
        MarketOrderBookSnapshot,
        MarketSnapshot,
    )
    from aion.quant.data_quality import build_data_quality_scorecard

    normalized = _normalize(symbol)
    rows = list(
        reversed(
            (
                await db.execute(
                    select(MarketCandle)
                    .where(
                        MarketCandle.symbol == normalized,
                        MarketCandle.interval == interval,
                        MarketCandle.is_final.is_(True),
                    )
                    .order_by(MarketCandle.open_time.desc())
                    .limit(500)
                )
            ).scalars().all()
        )
    )
    latest_snap = await db.scalar(
        select(MarketSnapshot)
        .where(MarketSnapshot.symbol == normalized)
        .order_by(MarketSnapshot.captured_at.desc())
        .limit(1)
    )
    micro_counts = {
        "orderbook_snapshots": int(
            await db.scalar(
                select(func.count()).select_from(MarketOrderBookSnapshot).where(MarketOrderBookSnapshot.symbol == normalized)
            )
            or 0
        ),
        "agg_trades": int(
            await db.scalar(
                select(func.count()).select_from(MarketAggTrade).where(MarketAggTrade.symbol == normalized)
            )
            or 0
        ),
        "liquidations": int(
            await db.scalar(
                select(func.count()).select_from(MarketLiquidation).where(MarketLiquidation.symbol == normalized)
            )
            or 0
        ),
        "long_short_ratios": int(
            await db.scalar(
                select(func.count()).select_from(MarketLongShortRatio).where(MarketLongShortRatio.symbol == normalized)
            )
            or 0
        ),
    }
    now = utcnow()
    ex_ts = latest_snap.source_ts if (latest_snap and latest_snap.source_ts) else None
    cap_ts = latest_snap.captured_at if latest_snap else None
    scorecard = build_data_quality_scorecard(
        rows,
        interval_seconds=INTERVAL_SECONDS[interval],
        as_of=now,
        exchange_time=ex_ts,
        snapshot_captured_at=cap_ts,
        max_staleness_seconds=float(INTERVAL_SECONDS[interval] + settings.market_stale_seconds),
        microstructure_counts=micro_counts,
    )
    return {"symbol": normalized, "interval": interval, **scorecard}
