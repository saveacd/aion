"""Production observability, Prometheus business metrics, SLO alert rules,
backup/restore drill verification, and mainnet canary/freeze governance
(PHASE 07 — v2.20).
"""

from __future__ import annotations

import datetime as dt
import os
import resource
import shutil
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from aion.core.config import Settings
from aion.quant.datasets import INTERVAL_SECONDS

MONITORED_INTERVAL = "15m"
MARKET_GAP_SLOTS = 96


def collect_host_resource_metrics() -> dict[str, float]:
    """Collect lightweight process/host CPU load, memory RSS, and disk headroom."""
    rss_kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    # On Linux ru_maxrss is in kilobytes.
    rss_bytes = float(rss_kb) * 1024.0
    try:
        load_1m, load_5m, _ = os.getloadavg()
    except OSError:
        load_1m, load_5m = 0.0, 0.0
    disk = shutil.disk_usage("/")
    return {
        "memory_rss_bytes": rss_bytes,
        "disk_free_bytes": float(disk.free),
        "disk_used_ratio": round(disk.used / max(1, disk.total), 4),
        "cpu_load_1m": round(load_1m, 4),
        "cpu_load_5m": round(load_5m, 4),
    }


async def collect_business_metrics(
    db: AsyncSession, *, symbols: Sequence[str] = (),
) -> dict[str, Any]:
    """Gather trading, market quality, protection consistency, and AI cost gauges."""
    from aion.models import (
        AutopilotConfig,
        FactorResearchTask,
        LivePosition,
        MarketSnapshot,
        ModelCall,
        Order,
        PaperPosition,
        ReconciliationRun,
        TradeOutcome,
        User,
    )
    from aion.models.market import MarketCandleRevision

    now = dt.datetime.now(dt.UTC)

    async def _count(model: Any, *where: Any) -> int:
        stmt = select(func.count()).select_from(model)
        for cond in where:
            stmt = stmt.where(cond)
        return int((await db.execute(stmt)).scalar_one() or 0)

    window_24h = now - dt.timedelta(hours=24)
    orders_total = await _count(Order)
    orders_rejected = await _count(Order, Order.status == "REJECTED")
    orders_24h_total = await _count(Order, Order.created_at >= window_24h)
    orders_24h_rejected = await _count(
        Order, Order.created_at >= window_24h, Order.status == "REJECTED"
    )
    orders_unknown = await _count(Order, Order.status == "UNKNOWN")
    rejection_rate_24h = (orders_24h_rejected / orders_24h_total) if orders_24h_total > 0 else 0.0
    rejection_rate = rejection_rate_24h if orders_24h_total > 0 else (
        (orders_rejected / orders_total) if orders_total > 0 else 0.0
    )

    active_stop = (
        select(Order.id)
        .where(
            Order.exchange_order_id == LivePosition.sl_order_id,
            Order.user_id == LivePosition.user_id,
            Order.mode == LivePosition.mode,
            Order.symbol == LivePosition.symbol,
            Order.position_side == LivePosition.position_side,
            Order.purpose == "PROTECTIVE",
            Order.order_type.in_(("STOP", "STOP_MARKET")),
            Order.status.in_(("ACKNOWLEDGED", "PARTIALLY_FILLED")),
        )
        .exists()
    )
    unprotected_live = await _count(LivePosition, LivePosition.status == "OPEN", ~active_stop)
    blocking_reconcile = await _count(
        ReconciliationRun,
        ReconciliationRun.blocking.is_(True),
        ReconciliationRun.resolved.is_(False),
    )

    # Per-symbol staleness so one fresh symbol cannot mask another stale symbol (A18).
    if symbols:
        # One index lookup per subscription instead of scanning the snapshot history every scrape.
        per_sym_rows = (await db.execute(text("""
            SELECT subscription.symbol, (
                SELECT captured_at FROM market_snapshots
                WHERE symbol = subscription.symbol
                ORDER BY captured_at DESC LIMIT 1
            )
            FROM unnest(CAST(:symbols AS varchar[])) AS subscription(symbol)
        """), {"symbols": list(symbols)})).all()
    else:
        per_sym_rows = (await db.execute(
            select(MarketSnapshot.symbol, func.max(MarketSnapshot.captured_at)).group_by(MarketSnapshot.symbol)
        )).all()
    market_staleness_by_symbol: dict[str, float] = {}
    for sym, latest_ts in per_sym_rows:
        if latest_ts is None:
            continue
        ts_aware = latest_ts if latest_ts.tzinfo is not None else latest_ts.replace(tzinfo=dt.UTC)
        market_staleness_by_symbol[str(sym)] = round(max(0.0, (now - ts_aware).total_seconds()), 2)
    market_staleness = max(market_staleness_by_symbol.values()) if market_staleness_by_symbol else -1.0

    model_calls_total = await _count(ModelCall)
    model_errors_total = await _count(ModelCall, ModelCall.status != "OK")
    total_cost_raw = await db.scalar(select(func.coalesce(func.sum(ModelCall.cost_usd), Decimal("0"))))
    model_cost_usd = float(total_cost_raw or 0.0)
    cost_24h_raw = await db.scalar(
        select(func.coalesce(func.sum(ModelCall.cost_usd), Decimal("0"))).where(
            ModelCall.created_at >= window_24h
        )
    )
    model_cost_usd_24h = float(cost_24h_raw or 0.0)

    research_queued = await _count(FactorResearchTask, FactorResearchTask.status == "QUEUED")
    research_failed = await _count(FactorResearchTask, FactorResearchTask.status == "FAILED")
    candle_revisions = await _count(MarketCandleRevision)

    from aion.models.trading import TradeIntent

    slippage_rows = (
        await db.execute(
            select(Order.side, Order.avg_fill_price, Order.price, TradeIntent.entry_price)
            .outerjoin(TradeIntent, Order.intent_id == TradeIntent.id)
            .where(Order.status == "FILLED", Order.avg_fill_price.is_not(None))
            .order_by(Order.created_at.desc())
            .limit(100)
        )
    ).all()
    slippage_samples: list[float] = []
    for side, fill_px, ord_px, intent_px in slippage_rows:
        ref = ord_px if ord_px is not None and ord_px > 0 else intent_px
        if ref is None or ref <= 0 or fill_px is None:
            continue
        raw_bps = float((fill_px - ref) / ref) * 10000.0
        signed_bps = raw_bps if str(side).upper() == "BUY" else -raw_bps
        slippage_samples.append(signed_bps)
    slippage_mean_bps = (
        sum(slippage_samples) / len(slippage_samples) if slippage_samples else 0.0
    )

    host = collect_host_resource_metrics()
    return {
        "users_total": await _count(User),
        "autopilot_enabled": await _count(AutopilotConfig, AutopilotConfig.enabled.is_(True)),
        "auto_execute_enabled": await _count(AutopilotConfig, AutopilotConfig.auto_execute.is_(True)),
        "live_positions_open": await _count(LivePosition, LivePosition.status == "OPEN"),
        "live_positions_unprotected": unprotected_live,
        "paper_positions_open": await _count(PaperPosition, PaperPosition.status == "OPEN"),
        "orders_total": orders_total,
        "orders_rejected_total": orders_rejected,
        "orders_24h_total": orders_24h_total,
        "orders_24h_rejected": orders_24h_rejected,
        "order_rejection_rate_24h": round(rejection_rate_24h, 6),
        "orders_unknown_open": orders_unknown,
        "order_rejection_rate": round(rejection_rate, 6),
        "order_slippage_bps_mean": round(slippage_mean_bps, 4),
        "reconciliation_blocking_runs": blocking_reconcile,
        "trade_outcomes_total": await _count(TradeOutcome),
        "market_staleness_seconds": round(market_staleness, 2),
        "market_staleness_max_seconds": round(market_staleness, 2),
        "market_staleness_by_symbol": market_staleness_by_symbol,
        "market_candle_revisions_total": candle_revisions,
        "model_calls_total": model_calls_total,
        "model_errors_total": model_errors_total,
        "model_cost_usd_total": round(model_cost_usd, 6),
        "model_cost_usd_24h": round(model_cost_usd_24h, 6),
        "research_tasks_queued": research_queued,
        "research_tasks_failed": research_failed,
        **host,
    }


async def production_observability(
    db: AsyncSession, settings: Settings,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Collect operator-facing metrics for the symbols subscribed by market ingest."""
    from aion.models.market import MarketCandle
    from aion.services.market_research import research_symbols

    symbols = research_symbols(settings)
    metrics = await collect_business_metrics(db, symbols=symbols)

    # Allow two polling cycles for the most recent close to arrive. Restrict
    # the scan to the configured instruments and indexed 24-hour candle ranges.
    now = dt.datetime.now(dt.UTC)
    step = INTERVAL_SECONDS[MONITORED_INTERVAL]
    end = dt.datetime.fromtimestamp((int(now.timestamp()) - 120) // step * step, dt.UTC)
    start = end - dt.timedelta(seconds=step * MARKET_GAP_SLOTS)
    rows = await db.execute(
        select(MarketCandle.symbol, func.count())
        .where(
            MarketCandle.symbol.in_(symbols),
            MarketCandle.interval == MONITORED_INTERVAL,
            MarketCandle.open_time >= start,
            MarketCandle.open_time < end,
            MarketCandle.close_time <= end,
            MarketCandle.is_final.is_(True),
            func.extract("epoch", MarketCandle.open_time) % step == 0,
        )
        .group_by(MarketCandle.symbol)
    )
    counts = {symbol: count for symbol, count in rows}
    gaps = {
        sym: round((MARKET_GAP_SLOTS - counts.get(sym, 0)) / MARKET_GAP_SLOTS, 6)
        for sym in symbols
    }
    metrics["market_candle_gap_ratio_24h_by_symbol"] = gaps
    metrics["market_candle_gap_ratio_24h_max"] = max(gaps.values())
    return metrics, evaluate_production_alerts(
        metrics,
        expected_symbols=symbols,
        max_staleness_seconds=settings.market_stale_seconds,
        daily_model_budget_warn_usd=settings.model_daily_budget_usd,
    )


def _prometheus_label(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def format_prometheus_exposition(
    metrics_map: Mapping[str, Any],
    *,
    business_available: bool = True,
    alerts: Sequence[Mapping[str, Any]] = (),
) -> str:
    """Format collected business and host metrics into valid Prometheus exposition text."""
    lines: list[str] = [
        "# HELP aion_up 1 when the AION process is serving",
        "# TYPE aion_up gauge",
        "aion_up 1",
        "# HELP aion_business_metrics_up 1 when the business metrics collection succeeded",
        "# TYPE aion_business_metrics_up gauge",
        f"aion_business_metrics_up {int(business_available)}",
    ]
    for key, val in sorted(metrics_map.items()):
        if isinstance(val, Mapping):
            continue
        metric_name = f"aion_{key}"
        lines.append(f"# TYPE {metric_name} gauge")
        lines.append(f"{metric_name} {val}")
    for field, metric in (
        ("market_staleness_by_symbol", "aion_market_snapshot_age_seconds"),
        ("market_candle_gap_ratio_24h_by_symbol", "aion_market_candle_gap_ratio_24h"),
    ):
        samples = metrics_map.get(field, {})
        if samples:
            lines.append(f"# TYPE {metric} gauge")
            for symbol, value in sorted(samples.items()):
                lines.append(f'{metric}{{symbol="{_prometheus_label(symbol)}"}} {value}')
    if business_available:
        lines.append("# TYPE aion_production_alert_active gauge")
        for alert in alerts:
            code = _prometheus_label(alert["code"])
            severity = _prometheus_label(alert["severity"])
            lines.append(f'aion_production_alert_active{{code="{code}",severity="{severity}"}} 1')
    return "\n".join(lines) + "\n"


def evaluate_production_alerts(
    metrics_map: Mapping[str, Any],
    *,
    max_staleness_seconds: float = 180.0,
    max_rejection_rate: float = 0.25,
    max_slippage_bps: float = 15.0,
    daily_model_budget_warn_usd: float = 25.0,
    expected_symbols: Sequence[str] = (),
) -> list[dict[str, Any]]:
    """Evaluate deterministic production SLO alert rules."""
    alerts: list[dict[str, Any]] = []

    if int(metrics_map.get("live_positions_unprotected", 0)) > 0:
        alerts.append({
            "code": "UNPROTECTED_LIVE_POSITION",
            "severity": "CRITICAL",
            "message": "Open live position(s) missing confirmed stop-loss protection.",
            "value": metrics_map["live_positions_unprotected"],
        })

    if int(metrics_map.get("reconciliation_blocking_runs", 0)) > 0:
        alerts.append({
            "code": "RECONCILIATION_BLOCKING_ACTIVE",
            "severity": "CRITICAL",
            "message": "Unresolved blocking exchange reconciliation discrepancy.",
            "value": metrics_map["reconciliation_blocking_runs"],
        })

    if int(metrics_map.get("orders_unknown_open", 0)) > 0:
        alerts.append({
            "code": "UNKNOWN_ORDER_STATE_PENDING",
            "severity": "WARN",
            "message": "Orders in UNKNOWN state awaiting exchange confirmation.",
            "value": metrics_map["orders_unknown_open"],
        })

    staleness = float(
        metrics_map.get("market_staleness_max_seconds", metrics_map.get("market_staleness_seconds", -1.0))
    )
    by_symbol_staleness = metrics_map.get("market_staleness_by_symbol", {})
    missing_symbols = [sym for sym in expected_symbols if sym not in by_symbol_staleness]
    if expected_symbols:
        by_symbol_staleness = {
            sym: by_symbol_staleness[sym] for sym in expected_symbols if sym in by_symbol_staleness
        }
        staleness = max(by_symbol_staleness.values(), default=-1.0)
    stale_symbols = [sym for sym, age in by_symbol_staleness.items() if age > max_staleness_seconds]
    if missing_symbols:
        alerts.append({
            "code": "STALE_MARKET_FEED",
            "severity": "CRITICAL",
            "message": f"Market snapshots missing for {', '.join(missing_symbols)}.",
            "value": staleness,
            "missing_symbols": missing_symbols,
            "stale_symbols": stale_symbols,
        })
    elif staleness < 0:
        alerts.append({
            "code": "STALE_MARKET_FEED",
            "severity": "CRITICAL",
            "message": "No market snapshots available; market feed unverified.",
            "value": staleness,
        })
    elif staleness > max_staleness_seconds or stale_symbols:
        alerts.append({
            "code": "STALE_MARKET_FEED",
            "severity": "WARN",
            "message": f"Market snapshot age {staleness:.1f}s exceeds {max_staleness_seconds:.0f}s.",
            "value": staleness,
            **({"stale_symbols": stale_symbols} if stale_symbols else {}),
        })

    market_gaps = metrics_map.get("market_candle_gap_ratio_24h_by_symbol", {})
    gapped_symbols = [sym for sym, gap in market_gaps.items() if gap >= 0.05]
    if gapped_symbols:
        alerts.append({
            "code": "MARKET_CANDLE_GAPS",
            "severity": "WARN",
            "message": f"At least 5% of the most recent 24h of 15m candles are missing for {', '.join(gapped_symbols)}.",
            "value": max(market_gaps.values()),
        })

    # Prefer rolling 24h order window when available (A18).
    orders_n = int(
        metrics_map["orders_24h_total"]
        if "orders_24h_total" in metrics_map
        else metrics_map.get("orders_total", 0)
    )
    rej_rate = float(
        metrics_map["order_rejection_rate_24h"]
        if "order_rejection_rate_24h" in metrics_map
        else metrics_map.get("order_rejection_rate", 0.0)
    )
    if orders_n >= 10 and rej_rate >= max_rejection_rate:
        alerts.append({
            "code": "HIGH_ORDER_REJECTION_RATE",
            "severity": "WARN",
            "message": f"Rolling 24h order rejection rate {rej_rate:.1%} exceeds {max_rejection_rate:.0%}.",
            "value": rej_rate,
        })

    slip_bps = float(metrics_map.get("order_slippage_bps_mean", 0.0))
    if slip_bps > max_slippage_bps:
        alerts.append({
            "code": "EXCESSIVE_SLIPPAGE",
            "severity": "WARN",
            "message": f"Mean execution slippage {slip_bps:.1f} bps exceeds {max_slippage_bps:.1f} bps.",
            "value": slip_bps,
        })

    # Prefer rolling 24h model spend over all-time cumulative cost (A18).
    cost = float(
        metrics_map["model_cost_usd_24h"]
        if "model_cost_usd_24h" in metrics_map
        else metrics_map.get("model_cost_usd_total", 0.0)
    )
    if cost >= daily_model_budget_warn_usd:
        alerts.append({
            "code": "MODEL_COST_THRESHOLD_EXCEEDED",
            "severity": "WARN",
            "message": f"Rolling 24h model spend ${cost:.2f} reached daily budget alert threshold.",
            "value": cost,
        })

    if float(metrics_map.get("disk_used_ratio", 0.0)) >= 0.90:
        alerts.append({
            "code": "LOW_DISK_HEADROOM",
            "severity": "CRITICAL",
            "message": "Filesystem utilization >= 90%.",
            "value": metrics_map["disk_used_ratio"],
        })

    return alerts


def build_release_and_incident_runbook(
    *, mainnet_unlocked: bool, current_version: str, release_frozen: bool = False,
    canary_cap: Decimal | None = None,
) -> dict[str, Any]:
    """Structured production Canary, Version Freeze, Rollback, and Human Takeover SOP."""
    canary_gate = "Configured notional cap + TOTP + hard RiskEngine"
    if canary_cap is None:
        canary_gate = "Configure a canary notional cap before this stage"
    return {
        "version": current_version,
        "mainnet_unlocked": mainnet_unlocked,
        "release_frozen": release_frozen,
        "mainnet_canary_notional_cap_usd": str(canary_cap) if canary_cap is not None else None,
        "canary_stages": [
            {"stage": "L3_PAPER", "gate": "14d + >=30 trades + positive net OOS/PAPER"},
            {"stage": "L4_TESTNET_SHADOW", "gate": "Zero reconciliation drift + protection handoff verified"},
            {"stage": "L5_MAINNET_CANARY", "gate": canary_gate},
        ],
        "human_takeover_steps": [
            "1. Engage EMERGENCY_STOP via POST /api/v1/system/controls (blocks all new entries immediately).",
            "2. Revoke or pause Autopilot auto_execute via PUT /api/v1/autopilot.",
            "3. Inspect open positions & protective orders via GET /api/v1/trading/orders?open_only=true.",
            "4. Close or reduce positions via POST /api/v1/trading/positions/{id}/close (EXIT remains permitted during emergency stop).",
            "5. Run database backup scripts/backup.sh before rolling back code or Alembic revision.",
        ],
    }
