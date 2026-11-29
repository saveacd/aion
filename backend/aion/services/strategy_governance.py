"""Hard approval gates, Champion–Challenger arena orchestration, and automated
decay rollback/demotion governance for strategy versions (v2.17-C).
"""
from __future__ import annotations

import uuid
from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from aion.quant.strategy_evolution import detect_strategy_decay, evaluate_champion_challenger


def is_independent_reviewer(owner_id: Any, reviewer_id: Any, reviewer_is_admin: bool) -> bool:
    """Only an administrator distinct from the strategy owner may approve."""
    return bool(reviewer_is_admin and owner_id is not None and reviewer_id is not None and owner_id != reviewer_id)


def validate_strategy_approval(assumptions: dict[str, Any], policy: Any) -> dict[str, Any]:
    """Validate actual PAPER/OOS evidence against the owner's active risk policy."""
    failures: list[str] = []

    def number(key: str) -> Decimal | None:
        try:
            return Decimal(str(assumptions[key]))
        except (KeyError, InvalidOperation, TypeError, ValueError):
            failures.append(f"MISSING_OR_INVALID_{key.upper()}")
            return None

    leverage = number("max_leverage")
    notional = number("max_position_notional_usd")
    max_dd = number("max_drawdown_pct")
    stop_loss = number("stop_loss_pct")
    paper_dd = number("paper_max_drawdown_pct")
    observation_days = number("paper_observation_days")
    paper_trades = number("paper_trade_count")

    if leverage is not None and leverage > Decimal(policy.max_leverage):
        failures.append("LEVERAGE_EXCEEDS_USER_POLICY")
    if notional is not None and notional > Decimal(policy.max_position_notional_usd):
        failures.append("POSITION_NOTIONAL_EXCEEDS_USER_POLICY")
    if max_dd is not None and max_dd > Decimal(policy.max_drawdown_pct):
        failures.append("STRATEGY_DRAWDOWN_EXCEEDS_USER_POLICY")
    if stop_loss is not None and (stop_loss <= 0 or stop_loss > Decimal(policy.max_drawdown_pct)):
        failures.append("STOP_LOSS_OUTSIDE_USER_POLICY")
    if paper_dd is not None and paper_dd > Decimal(policy.max_drawdown_pct):
        failures.append("PAPER_DRAWDOWN_EXCEEDS_USER_POLICY")
    if observation_days is not None and observation_days < 14:
        failures.append("PAPER_OBSERVATION_TOO_SHORT")
    if paper_trades is not None and paper_trades < 30:
        failures.append("PAPER_SAMPLE_TOO_SMALL")

    for key in ("oos_passed", "paper_pnl_positive", "funding_costs_included", "slippage_costs_included"):
        if assumptions.get(key) is not True:
            failures.append(f"REQUIRED_EVIDENCE_NOT_CONFIRMED_{key.upper()}")

    if "pbo" in assumptions and assumptions["pbo"] is not None:
        try:
            if Decimal(str(assumptions["pbo"])) > Decimal("0.50"):
                failures.append("PBO_EXCEEDS_APPROVAL_LIMIT")
        except (InvalidOperation, TypeError, ValueError):
            failures.append("INVALID_PBO_EVIDENCE")

    return {
        "passed": not failures,
        "failures": failures,
        "checked_against_user_policy": {
            "max_leverage": str(policy.max_leverage),
            "max_position_notional_usd": str(policy.max_position_notional_usd),
            "max_drawdown_pct": str(policy.max_drawdown_pct),
        },
        "evidence": {
            key: assumptions.get(key)
            for key in (
                "oos_passed",
                "paper_pnl_positive",
                "funding_costs_included",
                "slippage_costs_included",
                "paper_observation_days",
                "paper_trade_count",
                "paper_max_drawdown_pct",
                "pbo",
            )
            if key in assumptions or key != "pbo"
        },
    }


async def enforce_strategy_decay_governance(
    db: AsyncSession,
    *,
    strategy_id: uuid.UUID,
    user_id: uuid.UUID,
    live_metrics: Mapping[str, Any],
    max_drawdown_pct: float = 15.0,
    max_consecutive_losses: int = 5,
    min_rolling_sharpe: float = -0.25,
    actor: str = "evolution_supervisor",
) -> dict[str, Any]:
    """Detect strategy decay and execute automatic rollback to a prior approved
    version (or suspend the strategy when no prior stable version exists).
    """
    from aion.models.research import StrategyApproval
    from aion.models.trading import Strategy, StrategyVersion

    strategy = await db.scalar(
        select(Strategy)
        .where(Strategy.id == strategy_id, Strategy.user_id == user_id)
        .with_for_update()
    )
    if strategy is None:
        return {"status": "NOT_FOUND"}

    decay = detect_strategy_decay(
        live_metrics,
        max_drawdown_pct=max_drawdown_pct,
        max_consecutive_losses=max_consecutive_losses,
        min_rolling_sharpe=min_rolling_sharpe,
    )
    if not decay["decayed"] or strategy.state not in {"ACTIVE", "SHADOW"}:
        return {
            "status": "NO_ACTION",
            "strategy_id": str(strategy.id),
            "state": strategy.state,
            "active_version_id": str(strategy.active_version_id) if strategy.active_version_id else None,
            "decay": decay,
        }

    current_version = (
        await db.get(StrategyVersion, strategy.active_version_id)
        if strategy.active_version_id is not None
        else None
    )
    prior_approved = None
    if current_version is not None:
        prior_approved = await db.scalar(
            select(StrategyVersion)
            .where(
                StrategyVersion.strategy_id == strategy.id,
                StrategyVersion.is_approved.is_(True),
                StrategyVersion.version < current_version.version,
            )
            .order_by(StrategyVersion.version.desc())
            .limit(1)
        )

    previous_state = strategy.state
    previous_version_id = strategy.active_version_id
    if prior_approved is not None:
        strategy.active_version_id = prior_approved.id
        transition_action = "ROLLED_BACK_TO_APPROVED_VERSION"
        decision_code = "AUTO_ROLLBACK"
        target_version_id = prior_approved.id
    else:
        strategy.state = "SUSPENDED"
        transition_action = "SUSPENDED_NO_FALLBACK_VERSION"
        decision_code = "AUTO_SUSPENDED"
        target_version_id = current_version.id if current_version is not None else None

    if target_version_id is not None:
        db.add(
            StrategyApproval(
                user_id=user_id,
                strategy_version_id=target_version_id,
                decision=decision_code,
                reviewer=actor,
                note=f"Automated decay response: {', '.join(decay['triggers'])}",
                risk_check={
                    "prior_state": previous_state,
                    "prior_version_id": str(previous_version_id) if previous_version_id else None,
                    "decay": decay,
                    "live_metrics": dict(live_metrics),
                },
            )
        )
    await db.flush()
    return {
        "status": "ENFORCED",
        "action": transition_action,
        "strategy_id": str(strategy.id),
        "prior_state": previous_state,
        "state": strategy.state,
        "prior_version_id": str(previous_version_id) if previous_version_id else None,
        "active_version_id": str(strategy.active_version_id) if strategy.active_version_id else None,
        "decay": decay,
    }


async def run_champion_challenger_arena(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    symbol: str | None = None,
) -> dict[str, Any]:
    """Compare incumbent active strategy against evaluated StrategyCandidates."""
    from aion.models.research import StrategyCandidate
    from aion.models.trading import Strategy, StrategyVersion

    stmt = select(StrategyCandidate).where(StrategyCandidate.user_id == user_id)
    candidates = (await db.execute(stmt.order_by(StrategyCandidate.created_at.desc()).limit(100))).scalars().all()
    if symbol:
        sym_up = symbol.upper()
        candidates = [
            c for c in candidates if str((c.specification or {}).get("symbol", "")).upper() in {"", sym_up}
        ]

    active_strategy = await db.scalar(
        select(Strategy)
        .where(Strategy.user_id == user_id, Strategy.state == "ACTIVE")
        .order_by(Strategy.updated_at.desc())
        .limit(1)
    )
    champion_info: dict[str, Any] | None = None
    if active_strategy is not None:
        active_ver = (
            await db.get(StrategyVersion, active_strategy.active_version_id)
            if active_strategy.active_version_id
            else None
        )
        champ_score = float(((active_ver.risk_assumptions if active_ver else {}) or {}).get("score", 0.15))
        champion_info = {
            "strategy_id": str(active_strategy.id),
            "name": active_strategy.name,
            "score": champ_score,
            "healthy": True,
        }

    challenger_dicts: list[dict[str, Any]] = []
    baseline_streams: list[list[float]] = []
    for cand in candidates:
        ev = dict(cand.evaluation or {})
        bt = dict(ev.get("backtest") or {})
        gate = dict(bt.get("evaluation") or {})
        oos_rets = [float(x) for x in (bt.get("oos_bar_returns") or ()) if x is not None]
        if cand.status in {"PAPER", "APPROVED", "ACTIVE"} and len(oos_rets) >= 5:
            baseline_streams.append(oos_rets)
        challenger_dicts.append({
            "candidate_id": str(cand.id),
            "name": cand.name,
            "evaluation": gate,
            "overfitting": bt.get("overfitting") or gate.get("overfitting") or {},
            "marginal_contribution": bt.get("marginal_contribution") or gate.get("marginal_contribution") or {},
            "oos_bar_returns": oos_rets,
        })

    portfolio_returns: list[float] | None = None
    if baseline_streams:
        min_len = min(len(s) for s in baseline_streams)
        if min_len >= 5:
            portfolio_returns = [
                sum(s[i] for s in baseline_streams) / len(baseline_streams)
                for i in range(min_len)
            ]

    return evaluate_champion_challenger(
        champion_info,
        challenger_dicts,
        portfolio_returns=portfolio_returns,
    )
