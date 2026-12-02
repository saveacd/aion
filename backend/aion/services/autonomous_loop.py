"""PHASE 09 — v3.0 Autonomous Quantitative Research & Governance Closed Loop.

Coordinates the six-stage closed loop strictly within hard safety boundaries:
  1. Observe & Safety Gate (market data quality, SLO alerts, venue isolation)
  2. Multi-Lab Blind Research & Peer Replication (6 heterogeneous labs + lineage)
  3. Strategy Evolution & Champion-Challenger Governance (symbol-scoped + real health)
  4. Realized Outcome Attribution & Targeted Re-Research (evidence-keyed tasks)
  5. Model Budget & Resource Optimization (DynamicModelRouter contribution leaderboard,
     persisted across restarts in SystemSetting)
  6. Execution Boundary Verification (NEVER reads API secrets, NEVER bypasses RiskEngine,
     NEVER places live orders directly — all order execution flows through TradingToolGateway)
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aion import __version__
from aion.core.config import Settings
from aion.core.redis import distributed_lock
from aion.gateway.router import DynamicModelRouter
from aion.models import SystemSetting, TradingControlState
from aion.models.research import FactorResearchTask

logger = logging.getLogger(__name__)
LAB_CONTRIBUTION_SETTING_KEY = "v3_lab_contributions"


async def load_lab_contributions(db: AsyncSession) -> dict[str, dict[str, Any]]:
    """Load persisted laboratory contribution counters from SystemSetting."""
    row = await db.scalar(select(SystemSetting).where(SystemSetting.key == LAB_CONTRIBUTION_SETTING_KEY))
    if row is None or not isinstance(row.value, dict):
        return {}
    return {
        str(k): dict(v)
        for k, v in row.value.items()
        if isinstance(v, dict)
    }


async def save_lab_contributions(
    db: AsyncSession,
    delta: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Merge new laboratory validation counts into persistent SystemSetting."""
    if not delta:
        return await load_lab_contributions(db)
    await db.execute(
        pg_insert(SystemSetting).values(key=LAB_CONTRIBUTION_SETTING_KEY, value={}).on_conflict_do_nothing(
            index_elements=[SystemSetting.key]
        )
    )
    row = (
        await db.execute(
            select(SystemSetting).where(SystemSetting.key == LAB_CONTRIBUTION_SETTING_KEY).with_for_update()
        )
    ).scalar_one()
    merged = {str(key): dict(value) for key, value in row.value.items() if isinstance(value, dict)}
    for lab_id, stats in delta.items():
        if not isinstance(stats, dict):
            continue
        cur = merged.setdefault(
            str(lab_id),
            {"submitted": 0, "validated": 0, "best_oos_rank_ic": 0.0},
        )
        cur["submitted"] = int(cur.get("submitted", 0) or 0) + int(stats.get("submitted", 0) or 0)
        cur["validated"] = int(cur.get("validated", 0) or 0) + int(stats.get("validated", 0) or 0)
        cur["best_oos_rank_ic"] = round(
            max(
                float(cur.get("best_oos_rank_ic", 0.0) or 0.0),
                float(stats.get("best_oos_rank_ic", 0.0) or 0.0),
            ),
            6,
        )

    row.value = merged
    await db.flush()
    return merged


def optimize_research_resources(
    *,
    lab_contributions: dict[str, dict[str, Any]],
    model_cost_24h_usd: float,
    daily_budget_usd: float,
) -> dict[str, Any]:
    """Score laboratory contributions and compute budget-aware tier recommendations."""
    router = DynamicModelRouter()
    for lab_id, stats in sorted(lab_contributions.items()):
        submitted = int(stats.get("submitted", 0) or 0)
        validated = int(stats.get("validated", 0) or 0)
        best_ic = float(stats.get("best_oos_rank_ic", 0.0) or 0.0)
        router.record_outcome(
            lab_id,
            submitted=submitted,
            validated=validated,
            marginal_sharpe=best_ic * 2.0,
            cost_usd=0.0,
            failed=submitted > 0 and validated == 0,
        )

    utilization = (model_cost_24h_usd / daily_budget_usd) if daily_budget_usd > 0 else 0.0
    if utilization >= 0.90:
        budget_mode = "ECONOMICAL_ONLY"
    elif utilization >= 0.70:
        budget_mode = "CONSERVATIVE"
    else:
        budget_mode = "NORMAL"

    return {
        "budget_mode": budget_mode,
        "model_cost_24h_usd": round(model_cost_24h_usd, 6),
        "daily_budget_usd": round(daily_budget_usd, 4),
        "budget_utilization_ratio": round(utilization, 4),
        "remaining_budget_usd": str(max(Decimal("0"), Decimal(str(daily_budget_usd)) - Decimal(str(model_cost_24h_usd)))),
        "laboratory_leaderboard": router.leaderboard(),
    }


async def _safety_reasons(
    db: AsyncSession, settings: Settings, symbol: str, metrics: dict[str, Any], alerts: list[dict[str, Any]],
    venue_allowed: bool, venue_reason: str | None,
) -> list[str]:
    reasons = [f"CRITICAL_ALERT:{alert['code']}" for alert in alerts if alert["severity"] == "CRITICAL"]
    control = await db.scalar(select(TradingControlState).where(TradingControlState.id == 1))
    if control is not None:
        if control.emergency_stop:
            reasons.append("EMERGENCY_STOP")
        if control.pause_ai:
            reasons.append("AI_PAUSED")
    ages = metrics.get("market_staleness_by_symbol", {})
    age = ages.get(symbol)
    if age is None:
        reasons.append("SYMBOL_MARKET_FEED_UNVERIFIED")
    elif age > settings.market_stale_seconds:
        reasons.append("SYMBOL_MARKET_FEED_STALE")
    if not venue_allowed:
        reasons.append(venue_reason or "VENUE_ISOLATED")
    return reasons


async def assess_closed_loop_readiness(
    db: AsyncSession,
    *,
    settings: Settings,
    user_id: uuid.UUID,
    symbol: str = "BTCUSDT",
    interval: str = "15m",
    venue_id: str = "binance_usdm",
) -> dict[str, Any]:
    """Read-only snapshot of the v3.0 six-stage closed loop and safety guardrails."""
    from aion.exchange.venue import can_open_new_risk_shared
    from aion.services.observability import collect_business_metrics, evaluate_production_alerts
    from aion.services.research_lineage import query_lineage_graph
    from aion.services.strategy_governance import run_champion_challenger_arena

    sym = symbol.upper()
    metrics_map = await collect_business_metrics(db)
    alerts = evaluate_production_alerts(metrics_map)
    venue_allowed, venue_reason = await can_open_new_risk_shared(db, venue_id)
    halt_reasons = await _safety_reasons(db, settings, sym, metrics_map, alerts, venue_allowed, venue_reason)
    lineage = await query_lineage_graph(db, user_id=user_id, symbol=sym, limit=50)
    arena = await run_champion_challenger_arena(db, user_id=user_id, symbol=sym)
    persisted_labs = await load_lab_contributions(db)

    cost_24h = float(metrics_map.get("model_cost_usd_24h", 0.0) or 0.0)
    daily_budget = float(getattr(settings, "model_daily_budget_usd", 25.0) or 25.0)
    resource_plan = optimize_research_resources(
        lab_contributions=persisted_labs,
        model_cost_24h_usd=cost_24h,
        daily_budget_usd=daily_budget,
    )

    stages = [
        {
            "stage": "1_OBSERVE_AND_DATA_QUALITY",
            "status": "BLOCKED" if halt_reasons else ("WARN" if alerts else "READY"),
            "alerts_count": len(alerts),
            "critical_alerts": [alert["code"] for alert in alerts if alert["severity"] == "CRITICAL"],
            "halt_reasons": halt_reasons,
            "market_staleness_max_seconds": metrics_map.get("market_staleness_max_seconds", -1.0),
        },
        {
            "stage": "2_RESEARCH_AND_LINEAGE",
            "status": "READY",
            "lineage_nodes": lineage.get("node_count", 0),
            "lineage_edges": lineage.get("edge_count", 0),
            "counts_by_type": lineage.get("counts_by_type", {}),
        },
        {
            "stage": "3_STRATEGY_EVOLUTION_ARENA",
            "status": "READY",
            "champion": arena.get("champion"),
            "challengers_count": len(arena.get("leaderboard") or arena.get("challengers") or []),
            "recommended_promotion": arena.get("winner") or arena.get("recommended_promotion"),
        },
        {
            "stage": "4_RISK_AND_VENUE_ISOLATION",
            "status": "READY" if venue_allowed else "ISOLATED",
            "venue_id": venue_id,
            "venue_open_allowed": venue_allowed,
            "venue_reason": venue_reason,
            "risk_engine_enforced": True,
        },
        {
            "stage": "5_ATTRIBUTION_AND_RE_RESEARCH",
            "status": "READY",
            "trade_outcomes_total": metrics_map.get("trade_outcomes_total", 0),
            "research_tasks_queued": metrics_map.get("research_tasks_queued", 0),
        },
        {
            "stage": "6_RESOURCE_AND_BUDGET_OPTIMIZATION",
            "status": "CONSTRAINED" if resource_plan["budget_mode"] == "ECONOMICAL_ONLY" else "READY",
            **resource_plan,
        },
    ]

    overall = "BLOCKED" if halt_reasons else ("DEGRADED" if alerts else "READY")
    return {
        "version": __version__,
        "symbol": sym,
        "interval": interval,
        "venue_id": venue_id,
        "overall_status": overall,
        "stages": stages,
        "safety_invariants": {
            "risk_engine_enforced": True,
            "api_secrets_accessible_to_agents": False,
            "direct_order_execution_enabled": False,
            "mainnet_unlocked": bool(getattr(settings, "mainnet_enabled", False)),
        },
        "checked_at": dt.datetime.now(dt.UTC).isoformat(),
    }


async def _enqueue_market_research(
    db: AsyncSession, *, user_id: uuid.UUID, dataset: dict, peer_datasets: dict[str, dict],
    horizon_bars: int, budget_mode: str, now: dt.datetime,
) -> tuple[str, str | None]:
    """Persist one research run for each fresh closed bar without reusing arena selections."""
    from aion.quant.datasets import INTERVAL_SECONDS

    bars = dataset["bars"]
    cutoff = len(bars) * 7 // 10
    if len(range(0, cutoff - horizon_bars, horizon_bars)) < 25 or len(
        range(cutoff, len(bars) - horizon_bars, horizon_bars)
    ) < 15:
        return "INSUFFICIENT_RESEARCH_SAMPLE", None
    interval = dataset["interval"]
    symbol = dataset["symbol"]
    last_close = dt.datetime.fromisoformat(bars[-1]["end"])
    if not dt.timedelta(0) <= now - last_close <= dt.timedelta(seconds=2 * INTERVAL_SECONDS[interval]):
        return "WAITING_FOR_FRESH_CANDLE", None

    key = f"market-research:{symbol}:{interval}:{horizon_bars}:{last_close.isoformat()}"
    stmt = pg_insert(FactorResearchTask).values(
        user_id=user_id, symbol=symbol, interval=interval, horizon_bars=horizon_bars,
        idempotency_key=key, status="QUEUED", result={
            "trigger": "autonomous_market_observation",
            "research_budget_mode": budget_mode,
            "dataset": dataset,
            "peer_datasets": peer_datasets,
        },
    ).on_conflict_do_nothing(constraint="uq_factor_research_task_idempotency").returning(FactorResearchTask.id)
    task_id = await db.scalar(stmt)
    if task_id is not None:
        return "QUEUED", str(task_id)
    task_id = await db.scalar(select(FactorResearchTask.id).where(
        FactorResearchTask.user_id == user_id, FactorResearchTask.idempotency_key == key,
    ))
    return "ALREADY_SCHEDULED", str(task_id) if task_id is not None else None


async def run_autonomous_closed_loop_tick(
    db: AsyncSession,
    *,
    settings: Settings,
    user_id: uuid.UUID,
    symbol: str = "BTCUSDT",
    interval: str = "15m",
    horizon_bars: int = 4,
    venue_id: str = "binance_usdm",
    run_arena: bool = True,
    run_attribution: bool = True,
) -> dict[str, Any]:
    """Execute one bounded, deterministic cycle of the v3.0 closed loop.

    Never reads exchange API secrets, never bypasses RiskEngine, and never places
    live orders directly. All outputs are auditable and idempotent.
    """
    from aion.agents.research_network import run_blind_arena_cycle
    from aion.exchange.venue import can_open_new_risk_shared
    from aion.services.factor_service import freeze_research_dataset
    from aion.services.learning import attribute_outcomes_and_spawn_research
    from aion.services.market_research import research_symbols
    from aion.services.observability import collect_business_metrics, evaluate_production_alerts
    from aion.services.research_lineage import list_failed_fingerprints, persist_arena_lineage
    from aion.services.strategy_governance import run_champion_challenger_arena

    sym = symbol.upper()
    now = dt.datetime.now(dt.UTC)

    lock_key = f"autonomous-loop:{user_id}:{sym}:{interval}"
    acquired = await db.scalar(select(func.pg_try_advisory_xact_lock(func.hashtextextended(lock_key, 0))))
    if not acquired:
        return {
            "status": "BUSY", "symbol": sym, "interval": interval, "venue_id": venue_id,
            "arena": None, "attribution": None,
            "safety_invariants": {"risk_engine_enforced": True, "order_placed": False},
        }

    # Stage 1: Observe & Safety Gate
    metrics_map = await collect_business_metrics(db)
    alerts = evaluate_production_alerts(metrics_map)
    venue_allowed, venue_reason = await can_open_new_risk_shared(db, venue_id)
    halt_reasons = await _safety_reasons(db, settings, sym, metrics_map, alerts, venue_allowed, venue_reason)

    dataset = await freeze_research_dataset(db, sym, interval, now)
    dataset_eligible = bool((dataset.get("quality") or {}).get("eligible"))

    if not dataset_eligible:
        halt_reasons.append("DATASET_QUALITY_INELIGIBLE")
    if halt_reasons:
        cost_24h = float(metrics_map.get("model_cost_usd_24h", 0.0) or 0.0)
        daily_budget = float(getattr(settings, "model_daily_budget_usd", 25.0) or 25.0)
        persisted_labs = await load_lab_contributions(db)
        return {
            "status": "HALTED_SAFETY_GATE",
            "symbol": sym,
            "interval": interval,
            "venue_id": venue_id,
            "halt_reasons": halt_reasons,
            "venue_open_allowed": venue_allowed,
            "venue_reason": venue_reason,
            "dataset_id": dataset.get("dataset_id"),
            "dataset_quality": dataset.get("quality"),
            "arena": None,
            "strategy_governance": None,
            "attribution": None,
            "resource_optimization": optimize_research_resources(
                lab_contributions=persisted_labs,
                model_cost_24h_usd=cost_24h,
                daily_budget_usd=daily_budget,
            ),
            "safety_invariants": {
                "risk_engine_enforced": True,
                "api_secrets_accessible_to_agents": False,
                "order_placed": False,
            },
            "completed_at": dt.datetime.now(dt.UTC).isoformat(),
        }

    # Stage 2: Blind Multi-Lab Research with Peer Replication & Lineage Recording
    arena_report: dict[str, Any] | None = None
    lineage_counts: dict[str, int] | None = None
    peer_datasets: dict[str, dict[str, Any]] = {}
    if run_arena:
        cohort = [s for s in research_symbols(settings) if s != sym][:2]
        for peer_sym in cohort:
            peer_ds = await freeze_research_dataset(db, peer_sym, interval, now)
            if (peer_ds.get("quality") or {}).get("eligible"):
                peer_datasets[peer_sym] = peer_ds
        failed_fps = await list_failed_fingerprints(db, user_id=user_id, symbol=sym)
        arena_report = await asyncio.to_thread(
            run_blind_arena_cycle,
            dataset,
            horizon_bars=horizon_bars,
            peer_datasets=peer_datasets or None,
            failed_fingerprints=failed_fps,
        )
        if arena_report.get("status") == "COMPLETED":
            lineage_counts = await persist_arena_lineage(
                db,
                user_id=user_id,
                symbol=sym,
                dataset_id=str(dataset.get("dataset_id") or ""),
                arena_report=arena_report,
            )

    # Stage 3: Strategy Evolution Champion-Challenger Arena
    strategy_arena = await run_champion_challenger_arena(db, user_id=user_id, symbol=sym)

    attribution_result: dict[str, Any] | None = None
    if run_attribution:
        attribution_result = await attribute_outcomes_and_spawn_research(
            db, user_id=user_id, symbol=sym, interval=interval, horizon_bars=horizon_bars, commit=False,
        )

    # Stage 5: Model Resource & Budget Optimization (persisted across restarts)
    cost_24h = float(metrics_map.get("model_cost_usd_24h", 0.0) or 0.0)
    daily_budget = float(getattr(settings, "model_daily_budget_usd", 25.0) or 25.0)
    persisted_labs = await save_lab_contributions(
        db,
        (arena_report or {}).get("laboratory_contributions", {}),
    )
    resource_plan = optimize_research_resources(
        lab_contributions=persisted_labs,
        model_cost_24h_usd=cost_24h,
        daily_budget_usd=daily_budget,
    )

    task_status, task_id = "NOT_REQUESTED", None
    if run_arena:
        task_status, task_id = await _enqueue_market_research(
            db, user_id=user_id, dataset=dataset, peer_datasets=peer_datasets, horizon_bars=horizon_bars,
            budget_mode=resource_plan["budget_mode"], now=now,
        )

    await db.commit()
    return {
        "status": "COMPLETED",
        "market_research_task": {"status": task_status, "id": task_id},
        "symbol": sym,
        "interval": interval,
        "venue_id": venue_id,
        "venue_open_allowed": venue_allowed,
        "venue_reason": venue_reason,
        "dataset_id": dataset.get("dataset_id"),
        "dataset_quality": dataset.get("quality"),
        "arena": {
            "status": (arena_report or {}).get("status"),
            "family_size": (arena_report or {}).get("family_size", 0),
            "submissions_count": len((arena_report or {}).get("submissions", [])),
            "validated_count": sum(
                1 for s in (arena_report or {}).get("submissions", []) if s.get("passed")
            ),
            "awaiting_replication_count": sum(
                1
                for s in (arena_report or {}).get("submissions", [])
                if s.get("status") == "AWAITING_REPLICATION"
            ),
            "lineage_recorded": lineage_counts,
        }
        if arena_report is not None
        else None,
        "strategy_governance": {
            "champion": strategy_arena.get("champion"),
            "challengers_count": len(strategy_arena.get("leaderboard") or strategy_arena.get("challengers") or []),
            "recommended_promotion": strategy_arena.get("winner") or strategy_arena.get("recommended_promotion"),
        },
        "attribution": attribution_result,
        "resource_optimization": resource_plan,
        "safety_invariants": {
            "risk_engine_enforced": True,
            "api_secrets_accessible_to_agents": False,
            "order_placed": False,
        },
        "completed_at": dt.datetime.now(dt.UTC).isoformat(),
    }


async def run_forever(
    session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    *,
    interval_seconds: int = 1800,
) -> None:
    """Background PHASE 09 autonomous closed-loop scheduler with Redis lock."""
    from aion.models import User
    from aion.services.market_research import research_symbols

    logger.info("autonomous closed-loop worker started (interval=%ss)", interval_seconds)
    while True:
        try:
            async with distributed_lock("autonomous-loop", wait_seconds=0) as acquired:
                if acquired:
                    symbols = list(research_symbols(settings))[:3] or ["BTCUSDT"]
                    async with session_factory() as db:
                        users = (
                            await db.execute(
                                select(User).where(User.is_active.is_(True)).order_by(User.created_at.asc()).limit(20)
                            )
                        ).scalars().all()
                    for user in users:
                        for sym in symbols:
                            async with session_factory() as db:
                                try:
                                    await run_autonomous_closed_loop_tick(
                                        db,
                                        settings=settings,
                                        user_id=user.id,
                                        symbol=sym,
                                        interval="15m",
                                    )
                                except Exception:  # noqa: BLE001 - isolate per user/symbol
                                    await db.rollback()
                                    logger.exception("autonomous loop tick failed for user=%s symbol=%s", user.id, sym)
        except asyncio.CancelledError:
            logger.info("autonomous closed-loop worker stopped")
            raise
        except Exception:  # noqa: BLE001 - worker must survive transient failures
            logger.exception("autonomous closed-loop pass crashed")
        await asyncio.sleep(max(interval_seconds, 60))


__all__ = [
    "LAB_CONTRIBUTION_SETTING_KEY",
    "assess_closed_loop_readiness",
    "load_lab_contributions",
    "optimize_research_resources",
    "run_autonomous_closed_loop_tick",
    "run_forever",
    "save_lab_contributions",
]
