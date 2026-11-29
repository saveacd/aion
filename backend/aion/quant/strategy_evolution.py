"""Generate conservative, non-executing strategy research suggestions,
Champion–Challenger competition decisions, and decay rollback triggers (v2.17-B/C).
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from aion.quant import metrics


def build_strategy_evolution(
    factor_signals: dict[str, Any],
    regime: dict[str, Any],
    learning: dict[str, Any] | None = None,
    *,
    include_extended_families: bool = False,
) -> dict[str, Any]:
    signal = factor_signals.get("composite_signal")
    bias = factor_signals.get("bias", "NO_VALIDATED_FACTORS")
    label = regime.get("label", "UNKNOWN")
    suggestions: list[dict[str, str]] = []
    if signal is None or factor_signals.get("factor_count", 0) < 2:
        suggestions.append({"type": "DATA_GAP", "recommendation": "因子证据不足；维持观察，不提出策略参数变更。"})
    elif label == "HIGH_VOLATILITY":
        suggestions.append({"type": "RISK_REVIEW", "recommendation": "高波动状态：研究降低仓位或提高入场确认门槛；不得自动提高杠杆。"})
    elif label == "RANGING":
        suggestions.append({"type": "STRATEGY_RESEARCH", "recommendation": "震荡状态：优先回测均值回归与区间策略，避免追逐单边突破。"})
    elif label == "TRENDING":
        suggestions.append({"type": "STRATEGY_RESEARCH", "recommendation": "趋势状态：优先回测趋势跟随与突破确认策略，保留止损约束。"})
    if bias in {"BULLISH", "BEARISH"} and signal is not None and abs(float(signal)) >= 0.5:
        suggestions.append({"type": "SIGNAL_CONSENSUS", "recommendation": f"因子方向为 {bias} 且强度较高；交由六 AI 独立审查，不构成直接下单指令。"})

    # Mine historical PAPER outcomes by recorded regime. These are research
    # candidates only; small samples are explicitly marked inconclusive.
    regime_stats: dict[str, dict[str, float]] = {}
    for outcome in (learning or {}).get("recent_outcomes", []):
        outcome_regime = outcome.get("regime")
        r_value = outcome.get("r_multiple")
        if not outcome_regime or r_value is None:
            continue
        try:
            bucket = regime_stats.setdefault(str(outcome_regime), {"count": 0.0, "r_sum": 0.0})
            bucket["count"] += 1
            bucket["r_sum"] += float(r_value)
        except (TypeError, ValueError):
            continue
    for outcome_regime, stats in regime_stats.items():
        count = int(stats["count"])
        if count >= 5 and stats["r_sum"] / count < 0:
            suggestions.append({
                "type": "PERFORMANCE_REVIEW",
                "recommendation": f"历史 {outcome_regime} 环境下 {count} 笔近期结果的平均 R 为负；建议建立参数候选并进行独立样本外回测，不自动修改现有策略。",
            })

    eval_required = [
        "walk_forward",
        "purged_cv_embargo",
        "pbo_cscv",
        "fees_slippage",
        "funding",
        "volume_participation",
        "drawdown",
        "marginal_contribution",
    ]
    core_candidates: list[dict[str, Any]] = [
        {
            "name": "trend_confirmation_candidate",
            "strategy_kind": "trend_confirmation",
            "entry_confirmation": "two_consecutive_completed_bars_agree",
            "applicable_market": "TRENDING",
            "weighting_mode": "dynamic_icir",
            "evaluation_required": eval_required,
        },
        {
            "name": "range_reversion_candidate",
            "strategy_kind": "range_reversion",
            "entry_confirmation": "contrarian_factor_consensus_threshold",
            "applicable_market": "RANGING",
            "weighting_mode": "dynamic_icir",
            "evaluation_required": eval_required,
        },
        {
            "name": "high_volatility_defensive_candidate",
            "strategy_kind": "high_volatility_defensive",
            "entry_confirmation": "high_consensus_threshold_reduced_notional",
            "applicable_market": "HIGH_VOLATILITY",
            "weighting_mode": "dynamic_icir",
            "evaluation_required": eval_required,
        },
    ]
    for candidate in core_candidates:
        candidate["regime_match"] = candidate["applicable_market"] == label

    extended_candidates: list[dict[str, Any]] = [
        {
            "name": "regime_adaptive_blend_candidate",
            "strategy_kind": "regime_adaptive_blend",
            "entry_confirmation": "causal_30bar_regime_conditional_dispatch",
            "applicable_market": "MULTI_REGIME",
            "weighting_mode": "dynamic_icir",
            "regime_match": label in {"TRENDING", "RANGING", "HIGH_VOLATILITY"},
            "evaluation_required": eval_required,
        },
        {
            "name": "asymmetric_long_short_candidate",
            "strategy_kind": "asymmetric_long_short",
            "entry_confirmation": "asymmetric_long_short_conviction_thresholds",
            "applicable_market": "ASYMMETRIC",
            "weighting_mode": "dynamic_icir",
            "regime_match": False,
            "evaluation_required": eval_required,
        },
    ]
    candidates = [*core_candidates, *extended_candidates] if include_extended_families else core_candidates
    return {
        "mode": "SHADOW_RESEARCH_ONLY",
        "regime": label,
        "suggestions": suggestions,
        "candidate_strategies": candidates,
        "extended_candidates": extended_candidates,
        "historical_regime_stats": regime_stats,
        "learning_available": bool(learning and learning.get("total_outcomes")),
        "auto_parameter_changes": False,
        "auto_orders": False,
    }


def evaluate_champion_challenger(
    champion: Mapping[str, Any] | None,
    challengers: Sequence[Mapping[str, Any]],
    *,
    portfolio_returns: Sequence[float] | None = None,
    min_score_margin: float = 0.05,
    min_marginal_sharpe_delta: float = 0.02,
    max_pbo: float = 0.50,
    periods_per_year: int = 365,
) -> dict[str, Any]:
    """Deterministic Champion–Challenger arena referee (v2.17-C).

    A challenger can only win a ``PROMOTE_TO_GOVERNANCE`` recommendation if:
    1. It passed all OOS + anti-overfitting gates (``passed == True`` and ``pbo <= max_pbo``).
    2. It beats the incumbent champion's score by at least ``min_score_margin`` (when an
       active healthy champion exists).
    3. It demonstrates positive incremental Sharpe/return contribution against the
       supplied portfolio return stream (when ``portfolio_returns`` has >= 5 observations).

    Never bypasses human approval or the independent risk engine.
    """
    champ_score = float((champion or {}).get("score") or 0.0) if champion else None
    champ_healthy = bool((champion or {}).get("healthy", True)) if champion else False

    ranked_board: list[dict[str, Any]] = []
    for raw in challengers:
        cand_id = str(raw.get("candidate_id") or raw.get("name") or "unknown")
        eval_block = dict(raw.get("evaluation") or raw)
        passed = bool(eval_block.get("passed"))
        score = float(eval_block.get("score") or 0.0)
        overfit = dict(raw.get("overfitting") or eval_block.get("overfitting") or {})
        pbo = overfit.get("pbo")
        cand_rets = list(raw.get("oos_bar_returns") or ())

        mc = dict(raw.get("marginal_contribution") or eval_block.get("marginal_contribution") or {})
        if not mc and portfolio_returns is not None and len(portfolio_returns) >= 5 and len(cand_rets) >= 5:
            mc = metrics.marginal_contribution(
                portfolio_returns,
                cand_rets,
                candidate_weight=0.20,
                periods_per_year=periods_per_year,
            )

        reasons: list[str] = []
        if not passed:
            reasons.append("CANDIDATE_GATES_NOT_PASSED")
        if pbo is not None and float(pbo) > max_pbo:
            reasons.append("PBO_EXCEEDS_ARENA_LIMIT")
        if champ_score is not None and champ_healthy and score < champ_score + min_score_margin:
            reasons.append("INSUFFICIENT_SCORE_MARGIN_OVER_CHAMPION")
        if mc:
            sr_delta = mc.get("sharpe_delta")
            ret_delta = mc.get("return_delta")
            if sr_delta is not None and float(sr_delta) < min_marginal_sharpe_delta:
                reasons.append("INSUFFICIENT_MARGINAL_SHARPE_CONTRIBUTION")
            if ret_delta is not None and float(ret_delta) <= 0.0 and (sr_delta is None or float(sr_delta) <= 0.0):
                reasons.append("NON_POSITIVE_MARGINAL_RETURN")

        eligible = not reasons
        ranked_board.append({
            "candidate_id": cand_id,
            "name": str(raw.get("name") or cand_id),
            "score": round(score, 6),
            "passed_gates": passed,
            "pbo": pbo,
            "marginal_contribution": mc or None,
            "eligible_to_replace": eligible,
            "blocked_reasons": reasons,
        })

    ranked_board.sort(
        key=lambda row: (row["eligible_to_replace"], row["passed_gates"], row["score"]),
        reverse=True,
    )
    winner = next((row for row in ranked_board if row["eligible_to_replace"]), None)
    return {
        "champion_id": (champion or {}).get("strategy_id") or (champion or {}).get("candidate_id"),
        "champion_score": champ_score,
        "champion_healthy": champ_healthy,
        "recommended_action": "PROMOTE_TO_GOVERNANCE" if winner else "RETAIN_CHAMPION",
        "winner": winner,
        "leaderboard": ranked_board,
        "execution_enabled": False,
        "human_approval_required": True,
    }


def detect_strategy_decay(
    live_or_paper_metrics: Mapping[str, Any],
    *,
    max_drawdown_pct: float = 15.0,
    max_consecutive_losses: int = 5,
    min_rolling_sharpe: float = -0.25,
    min_trades_for_sharpe: int = 15,
) -> dict[str, Any]:
    """Evaluate rolling live/PAPER performance to trigger deterministic suspension or rollback."""
    triggers: list[str] = []
    dd = live_or_paper_metrics.get("max_drawdown_pct")
    streak = live_or_paper_metrics.get("consecutive_losses")
    rolling_sr = live_or_paper_metrics.get("rolling_sharpe")
    trades = int(live_or_paper_metrics.get("trades") or live_or_paper_metrics.get("trade_count") or 0)
    realized_pnl = live_or_paper_metrics.get("realized_pnl")

    if dd is not None and float(dd) >= max_drawdown_pct:
        triggers.append("MAX_DRAWDOWN_BREACHED")
    if streak is not None and int(streak) >= max_consecutive_losses:
        triggers.append("CONSECUTIVE_LOSS_STREAK_BREACHED")
    if (
        trades >= min_trades_for_sharpe
        and rolling_sr is not None
        and float(rolling_sr) < min_rolling_sharpe
    ):
        triggers.append("ROLLING_SHARPE_DECAYED")
    if trades >= 30 and realized_pnl is not None and float(realized_pnl) < 0.0:
        triggers.append("NEGATIVE_CUMULATIVE_PNL_AFTER_30_TRADES")

    decayed = bool(triggers)
    if "MAX_DRAWDOWN_BREACHED" in triggers:
        action = "ROLLBACK_OR_SUSPEND_IMMEDIATELY"
    elif decayed:
        action = "DEMOTE_TO_SUSPENDED_OR_PREVIOUS_VERSION"
    else:
        action = "HEALTHY"
    return {
        "decayed": decayed,
        "triggers": triggers,
        "recommended_action": action,
        "trades_observed": trades,
    }
