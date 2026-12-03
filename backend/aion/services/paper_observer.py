"""Market-candle-driven PAPER observer for research-approved candidates.

This module is deliberately isolated from exchange execution. It consumes only
persisted final candles and writes only PAPER ledger rows. It never constructs
or submits exchange orders.
"""
from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Sequence
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import and_, insert, or_, select
from sqlalchemy.ext.asyncio import async_sessionmaker

D = Decimal
FEE_BPS = D("4")
SLIPPAGE_BPS = D("2")
VOLUME_PARTICIPATION = D("0.10")


def paper_signal_for(
    kind: str,
    values: Sequence[float | None],
    threshold: float,
    *,
    window: Sequence | None = None,
    signals: dict | None = None,
    short_threshold: float | None = None,
    direction_mode: str = "BOTH",
    regime_label: str | None = None,
) -> str:
    """Translate causal completed-bar factor values into a PAPER side using the
    exact same signal & regime-switching logic as backtest (A02).
    """
    if window is not None and signals is not None:
        from aion.quant.strategy_research import resolve_strategy_signal

        return resolve_strategy_signal(
            window,
            signals,
            kind=kind,
            threshold=threshold,
            short_threshold=short_threshold,
            direction_mode=direction_mode,
        ).value

    if not values:
        return "FLAT"
    current = values[-1]
    if current is None:
        return "FLAT"

    active_kind = kind
    active_threshold = threshold
    if active_kind == "regime_adaptive_blend":
        label = regime_label or "TRENDING"
        if label == "RANGING":
            active_kind = "range_reversion"
            active_threshold = max(0.15, threshold * 1.1)
        elif label == "HIGH_VOLATILITY":
            active_kind = "high_volatility_defensive"
            active_threshold = max(0.35, threshold * 1.8)
        else:
            active_kind = "trend_confirmation"

    if active_kind == "trend_confirmation":
        if len(values) < 2 or values[-2] is None:
            return "FLAT"
        previous = values[-2]
        if current * previous <= 0 or min(abs(current), abs(previous)) < active_threshold:
            return "FLAT"
        value = current
    elif active_kind == "range_reversion":
        if abs(current) < active_threshold:
            return "FLAT"
        value = -current
    elif active_kind == "high_volatility_defensive":
        if abs(current) < active_threshold:
            return "FLAT"
        value = current
    elif active_kind == "asymmetric_long_short":
        short_thr = short_threshold if short_threshold is not None else active_threshold * 1.25
        if current > 0 and current >= active_threshold or current < 0 and abs(current) >= short_thr:
            value = current
        else:
            return "FLAT"
    else:
        return "FLAT"

    raw = "LONG" if value > 0 else "SHORT"
    if direction_mode == "LONG_ONLY" and raw == "SHORT":
        return "FLAT"
    if direction_mode == "SHORT_ONLY" and raw == "LONG":
        return "FLAT"
    return raw


def _profile(kind: str) -> tuple[Decimal, Decimal, Decimal]:
    """Return notional fraction, stop loss %, take profit % for PAPER only."""
    return {
        "trend_confirmation": (D("0.50"), D("3"), D("6")),
        "range_reversion": (D("0.35"), D("1.5"), D("2.5")),
        "high_volatility_defensive": (D("0.20"), D("2"), D("4")),
        "regime_adaptive_blend": (D("0.40"), D("2.5"), D("5")),
        "asymmetric_long_short": (D("0.30"), D("2"), D("4.5")),
    }.get(kind, (D("0.10"), D("1"), D("1")))


def is_new_observation_candle(
    candle_open_time: dt.datetime,
    last_processed: dt.datetime | None,
    session_created_at: dt.datetime,
) -> bool:
    """Only process bars opened after the PAPER session began.

    Historical candles may be used to warm up factor calculations, but must
    never create retrospective PAPER fills for a newly-created session.
    """
    def aware(value: dt.datetime) -> dt.datetime:
        return value if value.tzinfo is not None else value.replace(tzinfo=dt.UTC)

    candle_time = aware(candle_open_time)
    if last_processed is not None:
        return candle_time > aware(last_processed)
    return candle_time >= aware(session_created_at)


async def process_paper_sessions(session_factory: async_sessionmaker) -> int:
    """Advance up to 100 opted-in auto-PAPER sessions by newly closed candles."""
    from aion.models.factors import FactorRecord
    from aion.models.market import MarketCandle
    from aion.models.research import (
        PaperFundingCharge,
        PaperStrategySession,
        PaperTradeRecord,
        StrategyCandidate,
    )
    from aion.quant.strategy_research import as_backtest_candles, build_frozen_signal_series
    from aion.services.factor_service import load_factor_signal_candles
    from aion.services.paper_funding import load_bar_settlements, settle_late_publications

    advanced = 0
    now = dt.datetime.now(dt.UTC)
    poll = PaperStrategySession.metrics["last_observer_poll"].astext
    async with session_factory() as db:
        sessions = (await db.execute(
            select(PaperStrategySession).where(
                or_(PaperStrategySession.status == "OBSERVING", and_(
                    PaperStrategySession.status == "STOPPED",
                    PaperStrategySession.metrics["last_processed_candle"].astext.is_not(None),
                    or_(poll.is_(None), poll < (now - dt.timedelta(hours=8)).isoformat()),
                )), PaperStrategySession.candidate_id.is_not(None),
                PaperStrategySession.metrics["engine"].astext == "AUTO_MARKET_PAPER_V1",
            ).order_by(PaperStrategySession.metrics["last_observer_poll"].astext.asc().nulls_first(),
                       PaperStrategySession.created_at, PaperStrategySession.id)
            .with_for_update(skip_locked=True).limit(100)
        )).scalars().all()
        for session in sessions:
            metrics = dict(session.metrics or {})
            metrics["last_observer_poll"] = now.isoformat()
            session.metrics = dict(metrics)
            candidate = await db.scalar(select(StrategyCandidate).where(
                StrategyCandidate.id == session.candidate_id,
                StrategyCandidate.user_id == session.user_id,
            ))
            if candidate is None:
                session.status = "STOPPED"
                metrics["stop_reason"] = "CANDIDATE_MISSING"
                session.metrics = metrics
                continue
            spec = dict(candidate.specification or {})
            symbol, interval = spec.get("symbol"), spec.get("interval")
            if not symbol or not interval:
                continue
            last_raw = metrics.get("last_processed_candle")
            last_time = dt.datetime.fromisoformat(last_raw) if last_raw else None
            late_closed = late_total = D("0")
            if last_time is not None:
                late_closed, late_total = await settle_late_publications(db, session.id, interval, last_time)
            if late_total or late_closed:
                # Apply only newly inserted receipts, also to already closed sessions.
                old_cash = D(session.current_cash)
                session.current_cash = old_cash - late_closed
                equity = D(str(metrics.get("equity", old_cash))) - late_total
                peak = max(D(str(metrics.get("peak_equity", session.initial_cash))), equity)
                dd = max(D(str(metrics.get("max_drawdown_pct", 0))), (peak-equity)/peak*100) if peak > 0 else D("0")
                metrics.update(funding_paid=str(D(str(metrics.get("funding_paid", 0))) + late_total),
                               realized_pnl=str(D(str(metrics.get("realized_pnl", 0))) - late_closed),
                               unrealized_pnl=str(equity-D(session.current_cash)), equity=str(equity),
                               peak_equity=str(peak), max_drawdown_pct=str(dd))
                session.metrics = dict(metrics)
            if session.status == "STOPPED":
                continue
            candles_rows = (await db.execute(
                select(MarketCandle).where(
                    MarketCandle.symbol == symbol,
                    MarketCandle.interval == interval,
                    MarketCandle.is_final.is_(True),
                ).order_by(MarketCandle.open_time.desc()).limit(600)
            )).scalars().all()
            candles_rows = list(reversed(candles_rows))
            if len(candles_rows) < 3:
                continue
            session_created_at = session.created_at or dt.datetime.now(dt.UTC)
            factors = (await db.execute(select(FactorRecord).where(
                FactorRecord.user_id == session.user_id,
                FactorRecord.symbol == symbol,
                FactorRecord.interval == interval,
            ))).scalars().all()
            if not spec.get("factor_weights") and not spec.get("factor_ids") and not spec.get("factor_names"):
                factors = [
                    f for f in factors
                    if f.status == "ACTIVE" and (f.created_at is None or f.created_at <= session_created_at)
                ]
            candles = as_backtest_candles(candles_rows)
            signal_rows = await load_factor_signal_candles(
                db, symbol, interval, candles_rows, factors, as_of=dt.datetime.now(dt.UTC),
            )
            signals = build_frozen_signal_series(spec, factors, as_backtest_candles(signal_rows))
            kind = str(spec.get("strategy_kind", "trend_confirmation"))
            params = dict(spec.get("parameters") or {})
            threshold = float(params.get("signal_threshold") or {
                "trend_confirmation": 0.18,
                "range_reversion": 0.22,
                "high_volatility_defensive": 0.65,
                "regime_adaptive_blend": 0.20,
                "asymmetric_long_short": 0.24,
            }.get(kind, 1.0))
            short_threshold = (
                float(params["short_threshold"]) if params.get("short_threshold") is not None else None
            )
            direction_mode = str(params.get("direction_mode") or "BOTH")
            default_notional, default_stop, default_target = _profile(kind)
            notional_fraction = (
                D(str(params["max_notional_fraction"]))
                if params.get("max_notional_fraction") is not None
                else default_notional
            )
            stop_pct = D(str(params["stop_loss_pct"])) if params.get("stop_loss_pct") is not None else default_stop
            target_pct = (
                D(str(params["take_profit_pct"])) if params.get("take_profit_pct") is not None else default_target
            )
            new_candles = [c for c in candles if is_new_observation_candle(c.open_time, last_time, session_created_at)]
            settlements = await load_bar_settlements(db, symbol, new_candles)
            funding_rows = []
            funding_total = D(str(metrics.get("funding_paid", 0)))
            open_trade = await db.scalar(select(PaperTradeRecord).where(
                PaperTradeRecord.session_id == session.id,
                PaperTradeRecord.user_id == session.user_id,
                PaperTradeRecord.status == "OPEN",
            ).order_by(PaperTradeRecord.opened_at.desc()).limit(1).with_for_update())
            current_cash = D(session.current_cash)
            realized_pnl = D(str(metrics.get("realized_pnl", "0")))
            peak_equity = D(str(metrics.get("peak_equity", session.initial_cash)))
            max_drawdown = D(str(metrics.get("max_drawdown_pct", "0")))
            trade_count = int(metrics.get("trades", 0))
            for index, candle in enumerate(candles):
                if not is_new_observation_candle(candle.open_time, last_time, session_created_at):
                    continue
                if index == 0:
                    continue
                previous_values = [signals.get(candles[index - 1].open_time)]
                if index >= 2:
                    previous_values.insert(0, signals.get(candles[index - 2].open_time))
                side = paper_signal_for(
                    kind,
                    previous_values,
                    threshold,
                    window=candles[:index],
                    signals=signals,
                    short_threshold=short_threshold,
                    direction_mode=direction_mode,
                )
                # Protective exits are checked against the current bar; if both
                # barriers are touched, stop loss is conservatively first.
                blocked_reentry = False
                if open_trade is not None:
                    long_side = open_trade.side == "LONG"
                    entry = D(open_trade.entry_price)
                    stop = entry * (D("1") - stop_pct / 100) if long_side else entry * (D("1") + stop_pct / 100)
                    target = entry * (D("1") + target_pct / 100) if long_side else entry * (D("1") - target_pct / 100)
                    exit_price = None
                    if long_side and candle.low <= stop:
                        exit_price = min(stop, candle.open)
                        blocked_reentry = True
                    elif not long_side and candle.high >= stop:
                        exit_price = max(stop, candle.open)
                        blocked_reentry = True
                    elif long_side and candle.high >= target:
                        exit_price = max(target, candle.open)
                        blocked_reentry = True
                    elif not long_side and candle.low <= target:
                        exit_price = min(target, candle.open)
                        blocked_reentry = True
                    elif side != open_trade.side:
                        exit_price = candle.open
                    if exit_price is not None:
                        slip = SLIPPAGE_BPS / D("10000")
                        fill = exit_price * (D("1") - slip if long_side else D("1") + slip)
                        exit_fee = fill * D(open_trade.quantity) * FEE_BPS / D("10000")
                        direction = D("1") if long_side else D("-1")
                        gross = (fill - entry) * D(open_trade.quantity) * direction
                        total_fees = D(open_trade.fees) + exit_fee
                        pnl = gross - total_fees - D(open_trade.funding_paid)
                        open_trade.exit_price = fill
                        open_trade.fees = total_fees
                        open_trade.pnl = pnl
                        open_trade.status = "CLOSED"
                        open_trade.closed_at = candle.open_time
                        current_cash += pnl
                        realized_pnl += pnl
                        trade_count += 1
                        open_trade = None
                if open_trade is None and not blocked_reentry and side in {"LONG", "SHORT"}:
                    buying = side == "LONG"
                    slip = SLIPPAGE_BPS / D("10000")
                    fill = candle.open * (D("1") + slip if buying else D("1") - slip)
                    if fill > 0 and current_cash > 0:
                        quantity = min(
                            current_cash * notional_fraction / fill,
                            candle.volume * VOLUME_PARTICIPATION,
                        )
                        if quantity > 0:
                            entry_fee = fill * quantity * FEE_BPS / D("10000")
                            open_trade = PaperTradeRecord(
                                id=uuid.uuid4(), funding_paid=D("0"),
                                user_id=session.user_id, session_id=session.id, symbol=symbol,
                                side=side, quantity=quantity, entry_price=fill,
                                fees=entry_fee, status="OPEN", opened_at=candle.open_time,
                            )
                            db.add(open_trade)
                unrealized = D("0")
                if open_trade is not None:
                    direction = D("1") if open_trade.side == "LONG" else D("-1")
                    for settled_at, rate in settlements.get(candle.open_time, ()):
                        qty = D(open_trade.quantity).quantize(D("0.00000001"), rounding=ROUND_HALF_UP)
                        charge = (candle.close * qty * rate * direction).quantize(D("1e-12"), rounding=ROUND_HALF_UP)
                        funding_rows.append(dict(trade_id=open_trade.id, settled_at=settled_at, rate=rate,
                                                 reference_price=candle.close, amount=charge))
                        open_trade.funding_paid = D(open_trade.funding_paid) + charge
                        funding_total += charge
                    unrealized = ((candle.close - D(open_trade.entry_price)) * D(open_trade.quantity) * direction
                                  - D(open_trade.fees) - D(open_trade.funding_paid))
                equity = current_cash + unrealized
                peak_equity = max(peak_equity, equity)
                drawdown = ((peak_equity - equity) / peak_equity * 100) if peak_equity > 0 else D("0")
                max_drawdown = max(max_drawdown, drawdown)
                last_time = candle.open_time
                metrics.update({
                    "realized_pnl": str(realized_pnl), "trades": trade_count,
                    "unrealized_pnl": str(unrealized), "equity": str(equity),
                    "peak_equity": str(peak_equity), "max_drawdown_pct": str(max_drawdown),
                    "last_processed_candle": last_time.isoformat(), "funding_paid": str(funding_total),
                    "last_price": str(candle.close), "execution_mode": "PAPER",
                    "max_leverage": "1x", "engine": "AUTO_MARKET_PAPER_V1",
                })
                if max_drawdown >= D("20") or (trade_count >= 30 and realized_pnl <= 0):
                    session.status = "STOPPED"
                    candidate.status = "RETIRED"
                    metrics["stop_reason"] = "MAX_DRAWDOWN" if max_drawdown >= D("20") else "NON_POSITIVE_30_TRADE_PNL"
                    if open_trade is not None:
                        # PAPER liquidation is priced from the last completed bar;
                        # this is a simulated close, never an exchange instruction.
                        long_side = open_trade.side == "LONG"
                        slip = SLIPPAGE_BPS / D("10000")
                        fill = candle.close * (D("1") - slip if long_side else D("1") + slip)
                        exit_fee = fill * D(open_trade.quantity) * FEE_BPS / D("10000")
                        direction = D("1") if long_side else D("-1")
                        gross = (fill - D(open_trade.entry_price)) * D(open_trade.quantity) * direction
                        total_fees = D(open_trade.fees) + exit_fee
                        pnl = gross - total_fees - D(open_trade.funding_paid)
                        open_trade.exit_price = fill
                        open_trade.fees = total_fees
                        open_trade.pnl = pnl
                        open_trade.status = "CLOSED"
                        open_trade.closed_at = candle.close_time
                        current_cash += pnl
                        realized_pnl += pnl
                        trade_count += 1
                        metrics["realized_pnl"] = str(realized_pnl)
                        metrics["trades"] = trade_count
                        metrics["unrealized_pnl"] = "0"
                        metrics["equity"] = str(current_cash)
                        peak_equity = max(peak_equity, current_cash)
                        metrics["peak_equity"] = str(peak_equity)
                        metrics["max_drawdown_pct"] = str(max_drawdown)
                    break
            if funding_rows:
                await db.flush()
                await db.execute(insert(PaperFundingCharge), funding_rows)
            session.current_cash = current_cash
            session.metrics = metrics
            advanced += 1
        await db.commit()
    return advanced
