"""Hard approval gates, Champion–Challenger arena orchestration, and automated
decay rollback/demotion governance for strategy versions (v2.17-C).
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import math
import statistics
import uuid
from collections.abc import Mapping, Sequence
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
            value = Decimal(str(assumptions[key]))
            if not value.is_finite():
                raise ValueError("non-finite approval metric")
            return value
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

    if leverage is not None and not 1 <= leverage <= Decimal(policy.max_leverage):
        failures.append("LEVERAGE_EXCEEDS_USER_POLICY")
    if notional is not None and not 0 < notional <= Decimal(policy.max_position_notional_usd):
        failures.append("POSITION_NOTIONAL_EXCEEDS_USER_POLICY")
    if max_dd is not None and not 0 <= max_dd <= Decimal(policy.max_drawdown_pct):
        failures.append("STRATEGY_DRAWDOWN_EXCEEDS_USER_POLICY")
    if stop_loss is not None and (stop_loss <= 0 or stop_loss > Decimal(policy.max_drawdown_pct)):
        failures.append("STOP_LOSS_OUTSIDE_USER_POLICY")
    if paper_dd is not None and not 0 <= paper_dd <= Decimal(policy.max_drawdown_pct):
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
            pbo = Decimal(str(assumptions["pbo"]))
            if not pbo.is_finite() or pbo < 0:
                raise ValueError("invalid PBO")
            if pbo > Decimal("0.50"):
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


async def verify_version_approval(db: AsyncSession, strategy, version, policy) -> dict[str, Any]:
    """Resolve the exact candidate, OOS run and automated forward observations."""
    from sqlalchemy import String, cast, func

    from aion.models.account import AuditLog
    from aion.models.base import utcnow
    from aion.models.research import (
        FactorResearchTask,
        PaperStrategySession,
        PaperTradeRecord,
        StrategyBacktest,
        StrategyCandidate,
    )

    def unavailable(code: str) -> dict[str, Any]:
        return {"passed": False, "failures": [code]}

    if version.research_candidate_id is None:
        return unavailable("VERSION_RESEARCH_EVIDENCE_MISSING")
    candidate = await db.get(StrategyCandidate, version.research_candidate_id)
    if candidate is None or candidate.user_id != strategy.user_id or candidate.specification != version.params:
        return unavailable("VERSION_RESEARCH_EVIDENCE_MISMATCH")
    spec = candidate.specification
    task = await db.get(FactorResearchTask, candidate.source_research_task_id) if candidate.source_research_task_id else None
    if (task is None or task.status != "SUCCEEDED" or task.user_id != strategy.user_id or task.symbol != spec.get("symbol")
            or task.interval != spec.get("interval") or task.symbol not in strategy.symbols or task.interval != strategy.interval):
        return unavailable("RESEARCH_TASK_MISMATCH")

    oos = await db.scalar(select(StrategyBacktest).where(
        StrategyBacktest.user_id == strategy.user_id, StrategyBacktest.candidate_id == candidate.id,
        StrategyBacktest.sample == "out_of_sample", StrategyBacktest.status == "COMPLETED",
        StrategyBacktest.symbol == task.symbol, StrategyBacktest.interval == task.interval,
    ).order_by(StrategyBacktest.finished_at.desc(), StrategyBacktest.id.desc()).limit(1))
    report = (candidate.evaluation or {}).get("backtest") or {}
    overfitting = report.get("overfitting") or {}
    if overfitting.get("passed") is not True:
        return unavailable("OVERFITTING_GATE_NOT_PASSED")
    if oos is None or not oos.metrics or oos.metrics != report.get("out_of_sample") or oos.assumptions != report.get("assumptions"):
        return unavailable("OOS_LEDGER_MISSING_OR_MISMATCHED")

    session = await db.scalar(select(PaperStrategySession).where(
        PaperStrategySession.user_id == strategy.user_id, PaperStrategySession.candidate_id == candidate.id,
        PaperStrategySession.metrics["engine"].astext == "AUTO_MARKET_PAPER_V1",
    ).order_by(PaperStrategySession.created_at.desc(), PaperStrategySession.id.desc()).limit(1).with_for_update())
    if session is None or session.status == "STOPPED":
        return unavailable("FORWARD_PAPER_SESSION_UNAVAILABLE")
    manual = await db.scalar(select(AuditLog.id).join(
        PaperTradeRecord, cast(PaperTradeRecord.id, String) == AuditLog.target
    ).where(PaperTradeRecord.session_id == session.id, AuditLog.action.in_(("paper_trade.opened", "paper_trade.closed"))).limit(1))
    if manual:
        return unavailable("MANUALLY_EDITED_PAPER_SESSION")
    count, pnl, first, last = (await db.execute(select(
        func.count(), func.sum(PaperTradeRecord.pnl), func.min(PaperTradeRecord.opened_at), func.max(PaperTradeRecord.closed_at),
    ).where(PaperTradeRecord.session_id == session.id, PaperTradeRecord.user_id == strategy.user_id,
            PaperTradeRecord.status == "CLOSED", PaperTradeRecord.pnl.is_not(None),
            PaperTradeRecord.opened_at >= session.created_at,
            PaperTradeRecord.closed_at >= PaperTradeRecord.opened_at, PaperTradeRecord.closed_at <= utcnow()))).one()

    from aion.services.paper_funding import forward_funding_verified

    forward_funding = bool(first and last and await forward_funding_verified(db, session.id, task.symbol, first, last))
    assumptions = oos.assumptions
    try:
        slip = Decimal(str(assumptions.get("slippage_bps")))
        fee = Decimal(str(assumptions.get("fee_bps")))
        costs = fee.is_finite() and slip.is_finite() and fee > 0 and slip > 0
    except InvalidOperation:
        costs = False
    metrics = dict(version.risk_assumptions or {})
    metrics.update(
        stop_loss_pct=assumptions.get("stop_loss_pct"),
        oos_passed=(report.get("evaluation") or {}).get("passed") is True,
        paper_pnl_positive=pnl is not None and pnl > 0, paper_trade_count=count,
        paper_observation_days=(last - first).total_seconds() / 86400 if first and last else 0,
        paper_max_drawdown_pct=session.metrics.get("max_drawdown_pct"),
        funding_costs_included=assumptions.get("funding_history_complete") is True and forward_funding,
        slippage_costs_included=costs, pbo=overfitting.get("pbo"),
    )
    if metrics["pbo"] is None:
        return unavailable("PBO_LEDGER_MISSING")
    check = validate_strategy_approval(metrics, policy)
    check["evidence_refs"] = {
        "version_id": str(version.id), "candidate_id": str(candidate.id), "research_task_id": str(task.id),
        "oos_run_id": str(oos.id), "paper_session_id": str(session.id),
    }
    return check


def _metrics_fingerprint(live_metrics: Mapping[str, Any]) -> str:
    canonical = json.dumps(dict(sorted((str(k), v) for k, v in live_metrics.items())), sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()[:24]


async def collect_strategy_ledger_metrics(
    db: AsyncSession,
    *,
    strategy_id: uuid.UUID,
    user_id: uuid.UUID,
    mode: str = "PAPER",
) -> dict[str, Any] | None:
    """Compute rolling decay metrics from persisted ledger outcomes (A03)."""
    from sqlalchemy import String, cast, or_

    from aion.models.autopilot import TradeOutcome
    from aion.models.research import PaperStrategySession, PaperTradeRecord, StrategyApproval
    from aion.models.trading import Strategy

    strategy = await db.get(Strategy, strategy_id)
    if strategy is None or strategy.user_id != user_id or strategy.active_version_id is None:
        return None

    # Explicit version links are authoritative. Candidate names can change and
    # multiple candidates can share a name within one account.
    reviewed_sessions = select(StrategyApproval.risk_check["evidence_refs"]["paper_session_id"].astext).where(
        StrategyApproval.strategy_version_id == strategy.active_version_id,
        StrategyApproval.user_id == user_id, StrategyApproval.decision == "APPROVED",
    )
    sessions = (await db.scalars(select(PaperStrategySession).where(
        PaperStrategySession.user_id == user_id,
        or_(PaperStrategySession.strategy_version_id == strategy.active_version_id,
            cast(PaperStrategySession.id, String).in_(reviewed_sessions)),
    ))).all() if mode == "PAPER" else []
    max_dd_pct = None
    for session in sessions:
        raw_dd = (session.metrics or {}).get("max_drawdown_pct")
        if raw_dd is not None:
            with contextlib.suppress(TypeError, ValueError):
                value = float(raw_dd)
                if math.isfinite(value) and value >= 0:
                    max_dd_pct = max(max_dd_pct or 0.0, value)

    pnls: list[float] = []
    if sessions:
        latest = await db.scalars(
            select(PaperTradeRecord.pnl).where(
                PaperTradeRecord.user_id == user_id,
                PaperTradeRecord.session_id.in_([session.id for session in sessions]),
                PaperTradeRecord.status == "CLOSED", PaperTradeRecord.pnl.is_not(None),
            ).order_by(PaperTradeRecord.closed_at.desc(), PaperTradeRecord.id.desc()).limit(200)
        )
        pnls = [float(pnl) for pnl in reversed(latest.all())]
    if not pnls:
        latest = await db.scalars(
            select(TradeOutcome.pnl_usd).where(
                TradeOutcome.user_id == user_id,
                TradeOutcome.strategy_id == strategy_id,
                TradeOutcome.strategy_version_id == strategy.active_version_id,
                TradeOutcome.mode == mode,
            ).order_by(TradeOutcome.closed_at.desc(), TradeOutcome.id.desc()).limit(200)
        )
        pnls = [float(pnl) for pnl in reversed(latest.all())]
    if not pnls:
        return None

    consecutive_losses = 0
    for p in reversed(pnls):
        if p < 0:
            consecutive_losses += 1
        else:
            break

    rolling_sharpe: float | None = None
    if len(pnls) >= 5:
        mu = statistics.fmean(pnls)
        sd = statistics.stdev(pnls)
        if sd > 1e-12:
            rolling_sharpe = (mu / sd) * math.sqrt(len(pnls))

    return {
        "mode": mode,
        "strategy_version_id": str(strategy.active_version_id),
        "max_drawdown_pct": max_dd_pct,
        "consecutive_losses": consecutive_losses,
        "rolling_sharpe": rolling_sharpe,
        "trades": len(pnls),
        "realized_pnl": sum(pnls),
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
    expected_version_id: uuid.UUID | None = None,
    evaluation_window: str | None = None,
    evidence_source: str = "request",
) -> dict[str, Any]:
    """Detect strategy decay and execute idempotent automatic rollback to a prior
    approved version (or suspend when no prior stable version exists).

    Idempotency & version-binding guarantees (A03):
    - Under row lock, if ``expected_version_id`` does not match the current active
      version, returns ``STALE_VERSION`` without mutating the restored version.
    - Retries with the same ``evaluation_window`` or identical evidence digest
      after a rollback to the current version return ``ALREADY_ENFORCED`` and
      never suspend the newly restored fallback version.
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

    if expected_version_id is not None and strategy.active_version_id != expected_version_id:
        return {
            "status": "STALE_VERSION",
            "strategy_id": str(strategy.id),
            "state": strategy.state,
            "expected_version_id": str(expected_version_id),
            "active_version_id": str(strategy.active_version_id) if strategy.active_version_id else None,
        }

    metrics_digest = _metrics_fingerprint(live_metrics)
    window_key = (evaluation_window or "").strip() or None
    target_ver_str = str(strategy.active_version_id) if strategy.active_version_id else "none"
    idempotency_key = hashlib.sha256(
        f"{strategy.id}|{target_ver_str}|{window_key or metrics_digest}".encode()
    ).hexdigest()[:32]

    # Check prior automated decay actions for this strategy's versions to make
    # retries, duplicates, and concurrent calls strictly idempotent (A03).
    version_ids = (
        await db.execute(select(StrategyVersion.id).where(StrategyVersion.strategy_id == strategy.id))
    ).scalars().all()
    if version_ids:
        prior_actions = (
            await db.execute(
                select(StrategyApproval)
                .where(
                    StrategyApproval.user_id == user_id,
                    StrategyApproval.strategy_version_id.in_(version_ids),
                    StrategyApproval.decision.in_(("AUTO_ROLLBACK", "AUTO_SUSPENDED")),
                )
                .order_by(StrategyApproval.created_at.desc())
                .limit(20)
            )
        ).scalars().all()
        for prev in prior_actions:
            rc = prev.risk_check or {}
            prev_window = rc.get("evaluation_window")
            prev_digest = rc.get("metrics_digest")
            prev_idem = rc.get("idempotency_key")
            same_window = window_key is not None and prev_window == window_key
            same_idem = prev_idem == idempotency_key
            # Exact retry right after an AUTO_ROLLBACK: active_version_id is now the
            # restored fallback version (prev.strategy_version_id) and payload digest matches.
            retry_after_rollback = (
                prev.decision == "AUTO_ROLLBACK"
                and strategy.active_version_id == prev.strategy_version_id
                and prev_digest == metrics_digest
            )
            if same_idem or same_window or retry_after_rollback:
                return {
                    "status": "ALREADY_ENFORCED",
                    "idempotent_replay": True,
                    "action": (
                        "ROLLED_BACK_TO_APPROVED_VERSION"
                        if prev.decision == "AUTO_ROLLBACK"
                        else "SUSPENDED_NO_FALLBACK_VERSION"
                    ),
                    "strategy_id": str(strategy.id),
                    "state": strategy.state,
                    "active_version_id": str(strategy.active_version_id) if strategy.active_version_id else None,
                    "prior_version_id": rc.get("prior_version_id"),
                    "decay": rc.get("decay") or {},
                }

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
                    "evaluation_window": window_key,
                    "idempotency_key": idempotency_key,
                    "metrics_digest": metrics_digest,
                    "evidence_source": evidence_source,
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
        "evidence_source": evidence_source,
        "decay": decay,
    }


def _strategy_matches_symbol(strategy: Any, active_ver: Any | None, symbol: str | None) -> bool:
    """Verify whether an incumbent Strategy covers the requested symbol (A10)."""
    if not symbol:
        return True
    sym_up = symbol.upper()
    strat_symbols = getattr(strategy, "symbols", None) or ()
    if isinstance(strat_symbols, (list, tuple, set)) and strat_symbols:
        return sym_up in {str(s).upper() for s in strat_symbols}
    for container in (
        getattr(active_ver, "risk_assumptions", None) if active_ver is not None else None,
        getattr(active_ver, "parameters", None) if active_ver is not None else None,
    ):
        if isinstance(container, Mapping):
            raw_sym = container.get("symbol")
            if raw_sym:
                return str(raw_sym).upper() == sym_up
            raw_syms = container.get("symbols")
            if isinstance(raw_syms, (list, tuple, set)) and raw_syms:
                return sym_up in {str(s).upper() for s in raw_syms}
    return False


def _align_baseline_and_challenger(
    baseline_maps: Sequence[Mapping[str, float]],
    challenger_map: Mapping[str, float],
) -> tuple[list[float], list[float], bool]:
    """Intersect UTC timestamps between independent baseline streams and a challenger (A10)."""
    if not baseline_maps or not challenger_map:
        return [], [], False
    common = sorted(
        set(challenger_map.keys()).intersection(*(set(m.keys()) for m in baseline_maps))
    )
    if len(common) < 5:
        return [], [], False
    base_series = [
        sum(float(m[ts]) for m in baseline_maps) / len(baseline_maps)
        for ts in common
    ]
    cand_series = [float(challenger_map[ts]) for ts in common]
    return base_series, cand_series, True


async def run_champion_challenger_arena(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    symbol: str | None = None,
) -> dict[str, Any]:
    """Compare same-symbol incumbent active strategy against evaluated StrategyCandidates (A10)."""
    from aion.models.research import StrategyCandidate
    from aion.models.trading import Strategy, StrategyVersion

    sym_up = symbol.upper() if symbol else None
    stmt = select(StrategyCandidate).where(StrategyCandidate.user_id == user_id)
    candidates = (await db.execute(stmt.order_by(StrategyCandidate.created_at.desc()).limit(100))).scalars().all()
    if sym_up:
        candidates = [
            c for c in candidates if str((c.specification or {}).get("symbol", "")).upper() == sym_up
        ]

    active_strategies = (
        await db.execute(
            select(Strategy)
            .where(Strategy.user_id == user_id, Strategy.state == "ACTIVE")
            .order_by(Strategy.updated_at.desc())
            .limit(20)
        )
    ).scalars().all()

    champion_info: dict[str, Any] | None = None
    champion_return_map: dict[str, float] | None = None
    for strat in active_strategies:
        ver = await db.get(StrategyVersion, strat.active_version_id) if strat.active_version_id else None
        if not _strategy_matches_symbol(strat, ver, sym_up):
            continue
        ledger = await collect_strategy_ledger_metrics(db, strategy_id=strat.id, user_id=user_id)
        decay_status = detect_strategy_decay(ledger) if ledger else {"decayed": False, "triggers": []}
        champ_score = float(((ver.risk_assumptions if ver else {}) or {}).get("score", 0.15))
        champion_info = {
            "strategy_id": str(strat.id),
            "name": strat.name,
            "symbol": sym_up,
            "score": champ_score,
            "healthy": not bool(decay_status.get("decayed")),
            "decay_triggers": decay_status.get("triggers", []),
        }
        raw_champ_map = ((ver.risk_assumptions if ver else {}) or {}).get("oos_bar_returns_by_time")
        if isinstance(raw_champ_map, Mapping) and raw_champ_map:
            champion_return_map = {str(k): float(v) for k, v in raw_champ_map.items()}
        break

    # Independent baseline excludes challengers being evaluated (use approved/active baseline only).
    baseline_maps_by_id: dict[str, dict[str, float]] = {}
    if champion_return_map:
        baseline_maps_by_id["__champion__"] = champion_return_map

    challenger_dicts: list[dict[str, Any]] = []
    timestamp_aligned_any = False
    for cand in candidates:
        ev = dict(cand.evaluation or {})
        bt = dict(ev.get("backtest") or {})
        gate = dict(bt.get("evaluation") or {})
        oos_by_time_raw = bt.get("oos_bar_returns_by_time")
        oos_by_time = (
            {str(k): float(v) for k, v in oos_by_time_raw.items() if v is not None}
            if isinstance(oos_by_time_raw, Mapping)
            else {}
        )
        oos_rets = [float(x) for x in (bt.get("oos_bar_returns") or ()) if x is not None]
        cand_id = str(cand.id)
        if cand.status in {"APPROVED", "ACTIVE"} and len(oos_by_time) >= 5:
            baseline_maps_by_id[cand_id] = oos_by_time
            # Active/approved incumbent baseline members are not mixed into challengers.
            continue
        challenger_dicts.append({
            "candidate_id": cand_id,
            "name": cand.name,
            "evaluation": gate,
            "overfitting": bt.get("overfitting") or gate.get("overfitting") or {},
            "marginal_contribution": bt.get("marginal_contribution") or gate.get("marginal_contribution") or {},
            "oos_bar_returns": oos_rets,
            "_oos_by_time": oos_by_time,
        })

    # Compute time-aligned marginal contribution against independent baseline for each challenger.
    from aion.quant import metrics as quant_metrics

    for item in challenger_dicts:
        cand_map = item.pop("_oos_by_time", {})
        other_baselines = [m for k, m in baseline_maps_by_id.items() if k != item["candidate_id"]]
        if other_baselines and cand_map:
            base_s, cand_s, ok = _align_baseline_and_challenger(other_baselines, cand_map)
            if ok:
                timestamp_aligned_any = True
                item["marginal_contribution"] = quant_metrics.marginal_contribution(
                    base_s,
                    cand_s,
                    candidate_weight=0.20,
                    periods_per_year=365,
                )
                item["oos_bar_returns"] = cand_s

    result = evaluate_champion_challenger(
        champion_info,
        challenger_dicts,
        portfolio_returns=None,
    )
    result["champion"] = champion_info
    result["symbol"] = sym_up
    result["timestamp_aligned"] = timestamp_aligned_any
    return result
