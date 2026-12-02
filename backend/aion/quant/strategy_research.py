"""Deterministic, non-executing strategy candidate backtests, factor combination
optimization, and constrained parameter search with anti-overfitting gates (v2.17-B).
"""
from __future__ import annotations

import math
import statistics
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

from aion.quant import metrics
from aion.quant.backtest import BacktestConfig, Candle, PositionState, Signal, run_backtest
from aion.quant.factor_ensemble import detect_market_regime
from aion.quant.factor_signals import normalize_factor_value
from aion.quant.factor_values import factor_series
from aion.quant.overfitting import (
    assess_overfitting_gate,
    deflated_sharpe_ratio,
    estimate_pbo_cscv,
    evaluate_purged_cv,
    multiple_testing_control,
    sample_moments,
)
from aion.quant.strategy_score import StrategyGate, evaluate_strategy

SUPPORTED_STRATEGY_KINDS = frozenset({
    "trend_confirmation",
    "range_reversion",
    "high_volatility_defensive",
    "regime_adaptive_blend",
    "asymmetric_long_short",
})

DIRECTION_MODES = frozenset({"BOTH", "LONG_ONLY", "SHORT_ONLY"})


def resolve_strategy_signal(
    window: Sequence[Candle],
    signals: Mapping[datetime, float],
    *,
    kind: str = "trend_confirmation",
    threshold: float = 0.18,
    short_threshold: float | None = None,
    direction_mode: str = "BOTH",
) -> Signal:
    """Single source of truth for causal bar-by-bar strategy direction (A02).
    Shared by both historical backtest and PAPER observer to guarantee identical
    direction, regime switching, and threshold semantics.
    """
    if not window:
        return Signal.FLAT
    value = signals.get(window[-1].open_time)
    if value is None:
        return Signal.FLAT

    active_kind = kind
    active_threshold = threshold
    if active_kind == "regime_adaptive_blend":
        regime_label = detect_market_regime(window[-30:])["label"] if len(window) >= 30 else "TRENDING"
        if regime_label == "RANGING":
            active_kind = "range_reversion"
            active_threshold = max(0.15, threshold * 1.1)
        elif regime_label == "HIGH_VOLATILITY":
            active_kind = "high_volatility_defensive"
            active_threshold = max(0.35, threshold * 1.8)
        else:
            active_kind = "trend_confirmation"

    if active_kind == "trend_confirmation":
        previous = signals.get(window[-2].open_time) if len(window) >= 2 else None
        if (
            previous is None
            or value * previous <= 0
            or min(abs(value), abs(previous)) < active_threshold
        ):
            return Signal.FLAT
        effective_val = value
    elif active_kind == "range_reversion":
        if abs(value) < active_threshold:
            return Signal.FLAT
        effective_val = -value
    elif active_kind == "high_volatility_defensive":
        if abs(value) < active_threshold:
            return Signal.FLAT
        effective_val = value
    elif active_kind == "asymmetric_long_short":
        short_thr = short_threshold if short_threshold is not None else active_threshold * 1.25
        if value > 0 and value >= active_threshold or value < 0 and abs(value) >= short_thr:
            effective_val = value
        else:
            return Signal.FLAT
    else:
        raise ValueError(f"unsupported strategy kind: {kind}")

    raw_signal = Signal.LONG if effective_val > 0 else Signal.SHORT
    if direction_mode == "LONG_ONLY" and raw_signal is Signal.SHORT:
        return Signal.FLAT
    if direction_mode == "SHORT_ONLY" and raw_signal is Signal.LONG:
        return Signal.FLAT
    return raw_signal


def build_frozen_signal_series(
    spec: Mapping[str, Any],
    factors: Sequence[Any],
    candles: Sequence[Candle],
) -> dict[datetime, float]:
    """Build causal consensus signals strictly from a candidate's frozen factor
    weights/subset when present, falling back to equal-weight consensus only
    for legacy specs without frozen weights (A02).
    """
    frozen_weights = spec.get("factor_weights")
    if isinstance(frozen_weights, Mapping) and frozen_weights:
        by_key: dict[str, Any] = {}
        for rec in factors:
            by_key[str(getattr(rec, "factor_name", ""))] = rec
            if getattr(rec, "id", None) is not None:
                by_key[str(rec.id)] = rec
        selected: list[Any] = []
        weights: dict[str, float] = {}
        for key, raw_w in frozen_weights.items():
            rec = by_key.get(str(key))
            try:
                w = float(raw_w)
            except (TypeError, ValueError):
                return {}
            if w > 0 and rec is None:
                return {}
            if w > 0:
                selected.append(rec)
                weights[str(getattr(rec, "factor_name", key))] = w
        return _build_consensus(selected, candles, factor_weights=weights) if selected else {}

    frozen_ids = spec.get("factor_ids") or spec.get("factor_names")
    if isinstance(frozen_ids, Sequence) and not isinstance(frozen_ids, str | bytes) and frozen_ids:
        allowed = {str(item) for item in frozen_ids}
        selected = [
            rec for rec in factors
            if str(getattr(rec, "id", "")) in allowed or str(getattr(rec, "factor_name", "")) in allowed
        ]
        matched = {
            key for rec in selected for key in (str(getattr(rec, "id", "")), str(getattr(rec, "factor_name", "")))
        }
        return _build_consensus(selected, candles) if allowed <= matched else {}

    return _build_consensus(factors, candles)


@dataclass(frozen=True, slots=True)
class _FactorConsensusStrategy:
    signals: Mapping[datetime, float]
    kind: str = "trend_confirmation"
    threshold: float = 0.18
    short_threshold: float | None = None
    direction_mode: str = "BOTH"
    min_candles: int = 1

    def on_candle(self, index: int, window: Sequence[Candle], position: PositionState | None) -> Signal:
        return resolve_strategy_signal(
            window,
            self.signals,
            kind=self.kind,
            threshold=self.threshold,
            short_threshold=self.short_threshold,
            direction_mode=self.direction_mode,
        )


def as_backtest_candles(rows: Sequence[Any]) -> list[Candle]:
    return [
        row if isinstance(row, Candle) else Candle(
            open_time=row.open_time,
            open=Decimal(row.open),
            high=Decimal(row.high),
            low=Decimal(row.low),
            close=Decimal(row.close),
            volume=Decimal(row.volume),
            interval_seconds=max(1, round((row.close_time - row.open_time).total_seconds())),
        )
        for row in rows
    ]


def _rank_vector(values: Sequence[float]) -> list[float]:
    indexed = sorted(enumerate(values), key=lambda pair: pair[1])
    ranks = [0.0] * len(values)
    i = 0
    while i < len(indexed):
        j = i
        while j + 1 < len(indexed) and abs(indexed[j + 1][1] - indexed[i][1]) <= 1e-12:
            j += 1
        avg_rank = (i + j) / 2.0 + 1.0
        for k in range(i, j + 1):
            ranks[indexed[k][0]] = avg_rank
        i = j + 1
    return ranks


def _pearson(xs: Sequence[float], ys: Sequence[float]) -> float:
    n = len(xs)
    if n < 3:
        return 0.0
    mx = math.fsum(xs) / n
    my = math.fsum(ys) / n
    vx = math.fsum((x - mx) ** 2 for x in xs)
    vy = math.fsum((y - my) ** 2 for y in ys)
    if vx <= 1e-18 or vy <= 1e-18:
        return 0.0
    cov = math.fsum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True))
    return max(-1.0, min(1.0, cov / math.sqrt(vx * vy)))


def _spearman(xs: Sequence[float], ys: Sequence[float]) -> float:
    if len(xs) < 4 or len(xs) != len(ys):
        return 0.0
    return _pearson(_rank_vector(xs), _rank_vector(ys))


def optimize_factor_combination(
    records: Sequence[Any],
    candles: Sequence[Candle],
    *,
    train_end: int,
    horizon_bars: int = 4,
    max_collinearity: float = 0.85,
    shrinkage: float = 0.50,
    max_single_weight: float = 0.60,
) -> dict[str, Any]:
    """Fit collinearity-pruned, ICIR-shrunk factor weights and optional pairwise
    interaction strictly on ``candles[:train_end]`` (zero holdout leakage).
    """
    if len(records) < 2 or not candles or train_end < 20:
        return {"signals": {}, "weights": {}, "interactions": [], "pruned": []}

    extracted: list[tuple[str, list[float | None]]] = []
    for idx, record in enumerate(records):
        direction = getattr(record, "direction", "POSITIVE")
        if direction == "NEGATIVE":
            sign = -1.0
        elif direction == "POSITIVE":
            sign = 1.0
        else:
            continue
        try:
            raw_series = factor_series(record, candles)
            norm_series: list[float | None] = []
            for raw in raw_series:
                if raw is None or not math.isfinite(float(raw)):
                    norm_series.append(None)
                else:
                    norm_series.append(normalize_factor_value(record.formula, float(raw)) * sign)
            name = str(getattr(record, "name", None) or f"{record.formula}_{idx}")
            extracted.append((name, norm_series))
        except (ValueError, TypeError, OverflowError):
            continue

    if len(extracted) < 2:
        return {"signals": {}, "weights": {}, "interactions": [], "pruned": []}

    # Compute forward open-to-close labels strictly inside [0, train_end).
    max_sig_idx = train_end - horizon_bars - 1
    forward_rets: dict[int, float] = {}
    for i in range(max(0, max_sig_idx)):
        entry_p = float(candles[i + 1].open)
        exit_p = float(candles[i + horizon_bars].close)
        if entry_p > 0:
            forward_rets[i] = exit_p / entry_p - 1.0

    # Score each factor on IS non-overlapping horizon slots to rank before pruning.
    icir_scores: dict[str, float] = {}
    for name, series in extracted:
        seg_ics: list[float] = []
        valid_indices = [
            i for i in range(0, max(0, max_sig_idx), max(1, horizon_bars))
            if i in forward_rets and series[i] is not None
        ]
        if len(valid_indices) >= 12:
            third = len(valid_indices) // 3
            for seg in range(3):
                sub = valid_indices[seg * third : (seg + 1) * third if seg < 2 else len(valid_indices)]
                xs = [float(series[i]) for i in sub if series[i] is not None]
                ys = [forward_rets[i] for i in sub if series[i] is not None]
                seg_ics.append(_spearman(xs, ys))
            mean_ic = statistics.fmean(seg_ics)
            sd_ic = statistics.stdev(seg_ics) if len(seg_ics) > 1 else 0.1
            icir_scores[name] = max(0.0, mean_ic / max(sd_ic, 0.05))
        else:
            icir_scores[name] = 0.0

    ranked = sorted(extracted, key=lambda item: icir_scores.get(item[0], 0.0), reverse=True)
    kept: list[tuple[str, list[float | None]]] = []
    pruned_pairs: list[tuple[str, list[float | None]]] = []
    for name, series in ranked:
        redundant = False
        for _, existing_series in kept:
            overlap_idx = [
                i for i in range(train_end)
                if series[i] is not None and existing_series[i] is not None
            ]
            if len(overlap_idx) >= 15:
                corr = abs(
                    _spearman(
                        [float(series[i]) for i in overlap_idx],
                        [float(existing_series[i]) for i in overlap_idx],
                    )
                )
                if corr > max_collinearity:
                    redundant = True
                    break
        if redundant:
            pruned_pairs.append((name, series))
        else:
            kept.append((name, series))

    while len(kept) < 2 and pruned_pairs:
        kept.append(pruned_pairs.pop(0))
    pruned = [name for name, _ in pruned_pairs]

    # Evaluate bounded conditional gate interaction on top 2 complementary factors.
    interactions: list[dict[str, Any]] = []
    if len(kept) >= 2:
        (n1, s1), (n2, s2) = kept[0], kept[1]
        common_is = [
            i for i in range(0, max(0, max_sig_idx), max(1, horizon_bars))
            if i in forward_rets and s1[i] is not None and s2[i] is not None
        ]
        if len(common_is) >= 12:
            corr_12 = abs(_spearman([float(s1[i]) for i in common_is], [float(s2[i]) for i in common_is]))
            if corr_12 < 0.50:
                # Conditional amplification: primary signal gated by secondary conviction.
                inter_series: list[float | None] = [
                    max(-1.0, min(1.0, float(a) * (0.5 + 0.5 * abs(float(b)))))
                    if (a is not None and b is not None)
                    else None
                    for a, b in zip(s1, s2, strict=True)
                ]
                inter_ic = _spearman(
                    [float(inter_series[i]) for i in common_is if inter_series[i] is not None],
                    [forward_rets[i] for i in common_is if inter_series[i] is not None],
                )
                base_ic = max(
                    _spearman([float(s1[i]) for i in common_is], [forward_rets[i] for i in common_is]),
                    _spearman([float(s2[i]) for i in common_is], [forward_rets[i] for i in common_is]),
                )
                if inter_ic > max(0.02, base_ic):
                    inter_name = f"gate({n1},{n2})"
                    kept.append((inter_name, inter_series))
                    icir_scores[inter_name] = max(icir_scores.get(n1, 0.1), inter_ic * 5.0)
                    interactions.append({
                        "name": inter_name,
                        "type": "conditional_conviction_gate",
                        "pair": [n1, n2],
                        "is_rank_ic": round(inter_ic, 6),
                    })

    m = len(kept)
    eq_w = 1.0 / m
    raw_scores = [max(0.0, icir_scores.get(name, 0.0)) for name, _ in kept]
    score_sum = math.fsum(raw_scores)
    emp_weights = [s / score_sum for s in raw_scores] if score_sum > 1e-9 else [eq_w] * m
    blended_w = [(1.0 - shrinkage) * ew + shrinkage * eq_w for ew in emp_weights]
    # Cap single factor weight and renormalize.
    eff_cap = max(max_single_weight, eq_w)
    capped_w = [min(eff_cap, w) for w in blended_w]
    w_sum = math.fsum(capped_w) or 1.0
    final_weights = {kept[i][0]: round(capped_w[i] / w_sum, 6) for i in range(m)}

    signals: dict[datetime, float] = {}
    for bar_idx, candle in enumerate(candles):
        num = 0.0
        den = 0.0
        for name, series in kept:
            val = series[bar_idx]
            if val is None:
                continue
            w = final_weights[name]
            num += val * w
            den += w
        if den > 0:
            signals[candle.open_time] = num / den

    return {
        "signals": signals,
        "weights": final_weights,
        "interactions": interactions,
        "pruned": pruned,
    }


def _build_consensus(
    records: Sequence[Any],
    candles: Sequence[Candle],
    *,
    factor_weights: Mapping[str, float] | None = None,
) -> dict[datetime, float]:
    if len(records) < 2 or not candles:
        return {}
    weighted: dict[datetime, float] = {}
    weights: dict[datetime, float] = {}
    for record in records:
        try:
            series = factor_series(record, candles)
            # Equal weights by default; frozen strategy weights when explicitly provided (A02).
            rec_name = str(getattr(record, "factor_name", "") or getattr(record, "name", ""))
            weight = float(factor_weights.get(rec_name, 1.0)) if factor_weights is not None else 1.0
            if record.direction == "NEGATIVE":
                sign = -1.0
            elif record.direction == "POSITIVE":
                sign = 1.0
            else:
                continue
            if weight <= 0:
                continue
            for candle, raw in zip(candles, series, strict=True):
                if raw is None:
                    continue
                signal = normalize_factor_value(record.formula, float(raw)) * sign
                weighted[candle.open_time] = weighted.get(candle.open_time, 0.0) + signal * weight
                weights[candle.open_time] = weights.get(candle.open_time, 0.0) + weight
        except (ValueError, TypeError, OverflowError):
            continue
    return {time: weighted[time] / weight for time, weight in weights.items() if weight > 0}


def _json_safe(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_json_safe(item) for item in value]
    return value


def _default_risk_profile(strategy_kind: str) -> tuple[float, Decimal, Decimal, Decimal]:
    return {
        "trend_confirmation": (0.18, Decimal("0.50"), Decimal("3"), Decimal("6")),
        "range_reversion": (0.22, Decimal("0.35"), Decimal("1.5"), Decimal("2.5")),
        "high_volatility_defensive": (0.65, Decimal("0.20"), Decimal("2"), Decimal("4")),
        "regime_adaptive_blend": (0.20, Decimal("0.40"), Decimal("2.5"), Decimal("5")),
        "asymmetric_long_short": (0.24, Decimal("0.30"), Decimal("2"), Decimal("4.5")),
    }[strategy_kind]


def _equity_returns(curve: Sequence[Any]) -> list[float]:
    rets: list[float] = []
    for prev_pt, cur_pt in zip(curve, curve[1:], strict=False):
        if prev_pt.equity > 0:
            rets.append(float((cur_pt.equity / prev_pt.equity) - Decimal("1")))
    return rets


def evaluate_factor_strategy(
    records: Sequence[Any],
    rows: Sequence[Any],
    *,
    fee_bps: Decimal = Decimal("4"),
    slippage_bps: Decimal = Decimal("2"),
    max_volume_participation: Decimal = Decimal("0.10"),
    funding_rate_by_index: dict[int, Decimal] | None = None,
    funding_history_complete: bool = False,
    strategy_kind: str = "trend_confirmation",
    weighting_mode: str = "equal",
    direction_mode: str = "BOTH",
    threshold_override: float | None = None,
    stop_loss_pct_override: Decimal | None = None,
    take_profit_pct_override: Decimal | None = None,
    n_search_trials: int = 1,
    pbo_report: dict[str, Any] | None = None,
    portfolio_baseline_returns: Sequence[float] | None = None,
    enforce_overfitting_gate: bool = False,
) -> dict[str, Any]:
    """Run one distinct candidate through chronological IS/OOS, walk-forward, and
    anti-overfitting diagnostics.
    """
    if strategy_kind not in SUPPORTED_STRATEGY_KINDS:
        return {"status": "BLOCKED", "reason": "UNSUPPORTED_STRATEGY_KIND", "execution_enabled": False}
    if direction_mode not in DIRECTION_MODES:
        return {"status": "BLOCKED", "reason": "UNSUPPORTED_DIRECTION_MODE", "execution_enabled": False}
    if len(records) < 2:
        return {"status": "BLOCKED", "reason": "NEED_AT_LEAST_TWO_ACTIVE_FACTORS", "execution_enabled": False}
    if len(rows) < 120:
        return {
            "status": "BLOCKED",
            "reason": "INSUFFICIENT_HISTORY_FOR_HOLDOUT",
            "candles": len(rows),
            "execution_enabled": False,
        }
    candles = as_backtest_candles(rows)
    split = int(len(candles) * 0.70)
    if split < 60 or len(candles) - split < 30:
        return {"status": "BLOCKED", "reason": "INSUFFICIENT_SPLIT_SAMPLES", "execution_enabled": False}
    holdout_start = candles[split].open_time
    # A factor definition must predate every candle used for OOS scoring.
    eligible_records = [
        record
        for record in records
        if getattr(record, "created_at", None) is not None and record.created_at <= holdout_start
    ]
    if len(eligible_records) < 2:
        return {
            "status": "BLOCKED",
            "reason": "FACTORS_NOT_PREEXISTING_AT_HOLDOUT_START",
            "holdout_start": holdout_start.isoformat(),
            "eligible_factor_count": len(eligible_records),
            "candidate_factor_count": len(records),
            "execution_enabled": False,
        }

    combo_meta: dict[str, Any] = {"weights": {}, "interactions": [], "pruned": []}
    if weighting_mode == "dynamic_icir":
        combo = optimize_factor_combination(eligible_records, candles, train_end=split)
        signal_map = combo["signals"]
        combo_meta = {
            "weights": combo["weights"],
            "interactions": combo["interactions"],
            "pruned": combo["pruned"],
        }
    else:
        signal_map = _build_consensus(eligible_records, candles)
    if not signal_map:
        return {"status": "BLOCKED", "reason": "NO_CAUSAL_FACTOR_SIGNAL_SERIES", "execution_enabled": False}

    default_thr, notional_fraction, default_stop, default_target = _default_risk_profile(strategy_kind)
    threshold = float(threshold_override) if threshold_override is not None else default_thr
    stop_pct = stop_loss_pct_override if stop_loss_pct_override is not None else default_stop
    target_pct = take_profit_pct_override if take_profit_pct_override is not None else default_target

    base_config = dict(
        initial_equity=Decimal("10000"),
        fee_bps=fee_bps,
        slippage_bps=slippage_bps,
        allow_short=(direction_mode != "LONG_ONLY"),
        max_volume_participation=max_volume_participation,
        max_notional_fraction=notional_fraction,
        execution_delay_bars=1,
        stop_loss_pct=stop_pct,
        take_profit_pct=target_pct,
    )
    strategy = _FactorConsensusStrategy(
        signal_map,
        kind=strategy_kind,
        threshold=threshold,
        direction_mode=direction_mode,
        min_candles=2 if strategy_kind in {"trend_confirmation", "regime_adaptive_blend"} else 1,
    )
    in_funding = {index: rate for index, rate in (funding_rate_by_index or {}).items() if index < split}
    ins = run_backtest(
        candles[:split],
        strategy,
        BacktestConfig(**base_config, funding_rate_by_index=in_funding),
    )
    if ins.error:
        return {"status": "BLOCKED", "reason": ins.error, "execution_enabled": False}

    fold_results = []
    test_start = split
    fold_width = max(1, (len(candles) - split) // 3)
    for fold_number in range(3):
        fold_start = test_start + fold_number * fold_width
        fold_end = len(candles) if fold_number == 2 else min(len(candles), fold_start + fold_width)
        if fold_start >= fold_end:
            continue
        fold_funding = {
            index - fold_start: rate
            for index, rate in (funding_rate_by_index or {}).items()
            if fold_start <= index < fold_end
        }
        fold = run_backtest(
            candles[fold_start:fold_end],
            strategy,
            BacktestConfig(**base_config, funding_rate_by_index=fold_funding),
        )
        if fold.error:
            return {"status": "BLOCKED", "reason": fold.error, "execution_enabled": False}
        fold_results.append((fold_number + 1, fold_start, fold_end, fold))
    if len(fold_results) != 3:
        return {"status": "BLOCKED", "reason": "INCOMPLETE_WALK_FORWARD_FOLDS", "execution_enabled": False}

    all_trades = [trade for _, _, _, result in fold_results for trade in result.trades]
    oos_bar_returns: list[float] = []
    oos_bar_returns_by_time: dict[str, float] = {}
    for _, _, _, result in fold_results:
        eq_pts = result.equity_curve
        for prev_pt, cur_pt in zip(eq_pts, eq_pts[1:], strict=False):
            if prev_pt.equity > 0:
                r = float((cur_pt.equity / prev_pt.equity) - Decimal("1"))
                oos_bar_returns.append(r)
                oos_bar_returns_by_time[cur_pt.time.isoformat()] = round(r, 8)
    is_bar_returns = _equity_returns(ins.equity_curve)

    fold_returns = [result.metrics.get("total_return") for _, _, _, result in fold_results]
    compounded_return = Decimal("1")
    for fold_return in fold_returns:
        compounded_return *= Decimal("1") + Decimal(str(fold_return or 0))
    dd_values = [result.metrics.get("max_drawdown_pct") for _, _, _, result in fold_results]
    dd_values = [Decimal(str(value)) for value in dd_values if value is not None]
    sharpe_values = [
        float(result.metrics["sharpe"])
        for _, _, _, result in fold_results
        if result.metrics.get("sharpe") is not None
    ]
    sortino_values = [
        float(result.metrics["sortino"])
        for _, _, _, result in fold_results
        if result.metrics.get("sortino") is not None
    ]
    gross_profit = sum((trade.pnl for trade in all_trades if trade.pnl > 0), Decimal("0"))
    gross_loss = -sum((trade.pnl for trade in all_trades if trade.pnl < 0), Decimal("0"))
    max_consecutive_losses = 0
    current_losses = 0
    for trade in all_trades:
        if trade.pnl < 0:
            current_losses += 1
            max_consecutive_losses = max(max_consecutive_losses, current_losses)
        else:
            current_losses = 0
    oos_periods = sum(fold_end - fold_start for _, fold_start, fold_end, _ in fold_results)
    periods_per_year = int(fold_results[0][3].metrics.get("periods_per_year") or 365)
    total_oos_return = compounded_return - Decimal("1")
    annualized_return = (
        (float(Decimal("1") + total_oos_return) ** (periods_per_year / max(oos_periods, 1))) - 1.0
        if total_oos_return > Decimal("-1")
        else -1.0
    )

    oos_candles = candles[split:]
    bench_rets = [
        float((oos_candles[i].close / oos_candles[i - 1].close) - Decimal("1"))
        for i in range(1, len(oos_candles))
        if oos_candles[i - 1].close > 0
    ]
    ab = metrics.net_alpha(oos_bar_returns, bench_rets, periods_per_year=periods_per_year)
    oos_es = metrics.expected_shortfall(oos_bar_returns, alpha=0.05)
    oos_turnover = metrics.turnover_ratio(all_trades, Decimal("10000"))
    oos_trading_cost = sum((t.fees + max(Decimal("0"), t.funding_paid) for t in all_trades), Decimal("0"))
    notionals_p10 = sorted(
        float(c.close * c.volume * min(Decimal("0.01"), max_volume_participation))
        for c in oos_candles
        if c.close > 0 and c.volume > 0
    )
    capacity_p10 = notionals_p10[max(0, int(len(notionals_p10) * 0.10) - 1)] if notionals_p10 else 0.0

    oos_sharpe = sum(sharpe_values) / len(sharpe_values) if sharpe_values else None
    oos_metrics = {
        "total_return": total_oos_return,
        "annualized_return": annualized_return,
        "max_drawdown_pct": max(dd_values) if dd_values else None,
        "sharpe": oos_sharpe,
        "sortino": sum(sortino_values) / len(sortino_values) if sortino_values else None,
        "win_rate": (sum(1 for trade in all_trades if trade.pnl > 0) / len(all_trades)) if all_trades else None,
        "profit_factor": (float(gross_profit / gross_loss) if gross_loss > 0 else None),
        "trade_count": len(all_trades),
        "expectancy": (sum((trade.pnl for trade in all_trades), Decimal("0")) / len(all_trades)) if all_trades else None,
        "trade_frequency_per_100_bars": (len(all_trades) * 100.0 / max(oos_periods, 1)),
        "max_consecutive_losses": max_consecutive_losses,
        "calmar": (
            annualized_return / float(max(dd_values) / Decimal("100"))
            if dd_values and max(dd_values) > 0
            else None
        ),
        "expected_shortfall": oos_es,
        "turnover": oos_turnover,
        "trading_cost_usd": oos_trading_cost,
        "capacity_p10_usd": round(capacity_p10, 2),
        "net_alpha": ab["alpha"],
        "beta": ab["beta"],
    }

    def _in_fold_purged_evaluator(
        train_indices: tuple[int, ...],
        test_indices: tuple[int, ...],
    ) -> list[float]:
        """Fit factor weights strictly on train_indices and backtest on test_indices (A07)."""
        if not train_indices or len(test_indices) < 4:
            return []
        test_start_idx = test_indices[0]
        test_end_idx = test_indices[-1] + 1
        train_candles = [candles[i] for i in train_indices]
        test_candles = candles[test_start_idx:test_end_idx]
        if weighting_mode == "dynamic_icir" and len(train_candles) >= 20:
            fold_combo = optimize_factor_combination(
                eligible_records,
                train_candles,
                train_end=len(train_candles),
            )
            fold_weights = fold_combo.get("weights") or None
        else:
            fold_weights = None
        fold_signal_map = _build_consensus(
            eligible_records,
            candles[:test_end_idx],
            factor_weights=fold_weights,
        )
        fold_strat = _FactorConsensusStrategy(
            fold_signal_map,
            kind=strategy_kind,
            threshold=threshold,
            direction_mode=direction_mode,
            min_candles=2 if strategy_kind in {"trend_confirmation", "regime_adaptive_blend"} else 1,
        )
        fold_fund = {
            index - test_start_idx: rate
            for index, rate in (funding_rate_by_index or {}).items()
            if test_start_idx <= index < test_end_idx
        }
        fold_bt = run_backtest(
            test_candles,
            fold_strat,
            BacktestConfig(**base_config, funding_rate_by_index=fold_fund),
        )
        if fold_bt.error:
            return []
        return _equity_returns(fold_bt.equity_curve)

    purged_cv_report = evaluate_purged_cv(
        candles,
        evaluator=_in_fold_purged_evaluator,
        n_splits=5,
        label_horizon_bars=2,
        embargo_pct=0.01,
        periods_per_year=periods_per_year,
    )
    purged_cv_report["in_fold_fitted"] = True
    skew, kurt = sample_moments(oos_bar_returns)
    dsr_report = (
        deflated_sharpe_ratio(
            oos_sharpe,
            n_obs=max(len(oos_bar_returns), 5),
            n_trials=max(1, n_search_trials),
            skewness=skew,
            excess_kurtosis=kurt,
            periods_per_year=periods_per_year,
        )
        if oos_sharpe is not None
        else {"status": "INSUFFICIENT_OBSERVATIONS", "dsr": None, "p_value": 1.0}
    )
    overfitting_summary = assess_overfitting_gate(
        purged_cv=purged_cv_report,
        pbo_report=pbo_report,
        dsr_report=dsr_report if n_search_trials > 1 else None,
        require_pbo=bool(enforce_overfitting_gate),
    )

    marginal_summary = None
    if portfolio_baseline_returns is not None and len(oos_bar_returns) >= 5:
        marginal_summary = metrics.marginal_contribution(
            portfolio_baseline_returns,
            oos_bar_returns,
            candidate_weight=0.20,
            periods_per_year=periods_per_year,
        )

    score = evaluate_strategy(
        ins.metrics,
        oos_metrics,
        overfitting=overfitting_summary if enforce_overfitting_gate else None,
        marginal_contribution=marginal_summary,
    )
    if not funding_history_complete:
        score["passed"] = False
        score["gate"] = "RESEARCH_ONLY"
        score["failures"] = [*score["failures"], "FUNDING_HISTORY_INCOMPLETE"]

    walk_forward = [
        {
            "fold": number,
            "start": candles[fold_start].open_time.isoformat(),
            "end": candles[fold_end - 1].close_time.isoformat(),
            "metrics": _json_safe(result.metrics),
            "trade_count": len(result.trades),
        }
        for number, fold_start, fold_end, result in fold_results
    ]
    return {
        "status": "COMPLETED",
        "evaluation": score,
        "overfitting": {
            **overfitting_summary,
            "purged_cv": purged_cv_report,
            "dsr_detail": dsr_report,
            "pbo_detail": pbo_report,
        },
        "marginal_contribution": _json_safe(marginal_summary) if marginal_summary is not None else None,
        "factor_combination": _json_safe(combo_meta),
        "in_sample": _json_safe({**ins.metrics, "equity_points": len(ins.equity_curve)}),
        "out_of_sample": _json_safe(oos_metrics),
        "oos_bar_returns": [round(r, 8) for r in oos_bar_returns],
        "oos_bar_returns_by_time": oos_bar_returns_by_time,
        "is_bar_returns": [round(r, 8) for r in is_bar_returns],
        "walk_forward": walk_forward,
        "assumptions": {
            "strategy_kind": strategy_kind,
            "direction_mode": direction_mode,
            "weighting_mode": weighting_mode,
            "signal_threshold": threshold,
            "fee_bps": str(fee_bps),
            "slippage_bps": str(slippage_bps),
            "max_volume_participation": str(max_volume_participation),
            "max_notional_fraction": str(notional_fraction),
            "stop_loss_pct": str(stop_pct),
            "take_profit_pct": str(target_pct),
            "execution_delay_bars": 1,
            "funding_settlement_count": len(funding_rate_by_index or {}),
            "funding_history_complete": funding_history_complete,
            "signal_source": (
                "pre-existing active factor definitions, ICIR-shrunk causal combination"
                if weighting_mode == "dynamic_icir"
                else "pre-existing active factor definitions, equal-weight causal formula series"
            ),
            "holdout_split": "chronological 70/30 with three sequential OOS folds + 5-fold Purged CV",
            "holdout_start": holdout_start.isoformat(),
            "eligible_factor_count": len(eligible_records),
            "n_search_trials": n_search_trials,
        },
        "execution_enabled": False,
        "human_approval_required": True,
    }


def search_constrained_strategy_candidates(
    records: Sequence[Any],
    rows: Sequence[Any],
    *,
    fee_bps: Decimal = Decimal("4"),
    slippage_bps: Decimal = Decimal("2"),
    max_volume_participation: Decimal = Decimal("0.10"),
    funding_rate_by_index: dict[int, Decimal] | None = None,
    funding_history_complete: bool = True,
    portfolio_baseline_returns: Sequence[float] | None = None,
    gate: StrategyGate | None = None,
) -> dict[str, Any]:
    """Run constrained parameter search over factor combinations, directions, and
    regime-adaptive templates with full PBO/CSCV, Purged CV, DSR, and BH FDR control.
    """
    if len(records) < 2:
        return {"status": "BLOCKED", "reason": "NEED_AT_LEAST_TWO_ACTIVE_FACTORS", "candidates": []}
    if len(rows) < 120:
        return {"status": "BLOCKED", "reason": "INSUFFICIENT_HISTORY_FOR_HOLDOUT", "candidates": []}

    search_grid: list[dict[str, Any]] = [
        {"name": "trend_equal_both", "strategy_kind": "trend_confirmation", "weighting_mode": "equal", "direction_mode": "BOTH", "threshold": 0.18},
        {"name": "trend_icir_both", "strategy_kind": "trend_confirmation", "weighting_mode": "dynamic_icir", "direction_mode": "BOTH", "threshold": 0.16},
        {"name": "trend_icir_long", "strategy_kind": "trend_confirmation", "weighting_mode": "dynamic_icir", "direction_mode": "LONG_ONLY", "threshold": 0.18},
        {"name": "range_icir_both", "strategy_kind": "range_reversion", "weighting_mode": "dynamic_icir", "direction_mode": "BOTH", "threshold": 0.22},
        {"name": "defensive_icir_both", "strategy_kind": "high_volatility_defensive", "weighting_mode": "dynamic_icir", "direction_mode": "BOTH", "threshold": 0.55},
        {"name": "regime_adaptive_icir", "strategy_kind": "regime_adaptive_blend", "weighting_mode": "dynamic_icir", "direction_mode": "BOTH", "threshold": 0.20},
        {"name": "asymmetric_icir_both", "strategy_kind": "asymmetric_long_short", "weighting_mode": "dynamic_icir", "direction_mode": "BOTH", "threshold": 0.22},
        {"name": "asymmetric_icir_short", "strategy_kind": "asymmetric_long_short", "weighting_mode": "dynamic_icir", "direction_mode": "SHORT_ONLY", "threshold": 0.24},
    ]
    n_trials = len(search_grid)

    raw_runs: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for spec in search_grid:
        res = evaluate_factor_strategy(
            records,
            rows,
            fee_bps=fee_bps,
            slippage_bps=slippage_bps,
            max_volume_participation=max_volume_participation,
            funding_rate_by_index=funding_rate_by_index,
            funding_history_complete=funding_history_complete,
            strategy_kind=spec["strategy_kind"],
            weighting_mode=spec["weighting_mode"],
            direction_mode=spec["direction_mode"],
            threshold_override=spec["threshold"],
            n_search_trials=n_trials,
            portfolio_baseline_returns=portfolio_baseline_returns,
            enforce_overfitting_gate=False,
        )
        if res.get("status") != "COMPLETED":
            return {"status": "BLOCKED", "reason": res.get("reason", "SEARCH_BLOCKED"), "candidates": []}
        raw_runs.append((spec, res))

    # Build full [n_trials][T_aligned] return matrix across IS + OOS for CSCV PBO.
    full_series = [res["is_bar_returns"] + res["oos_bar_returns"] for _, res in raw_runs]
    min_len = min(len(s) for s in full_series)
    aligned_matrix = [s[:min_len] for s in full_series]
    n_parts = 8 if min_len >= 32 else 4
    pbo_report = estimate_pbo_cscv(aligned_matrix, n_partitions=n_parts)

    p_values = [
        float(((res.get("overfitting") or {}).get("dsr_detail") or {}).get("p_value", 1.0))
        for _, res in raw_runs
    ]
    fdr_report = multiple_testing_control(p_values, alpha=0.10)

    policy = gate or StrategyGate()
    evaluated_candidates: list[dict[str, Any]] = []
    for idx, (spec, res) in enumerate(raw_runs):
        q_val = fdr_report["bh_q_values"][idx]
        purged_cv_rep = res["overfitting"]["purged_cv"]
        dsr_rep = res["overfitting"]["dsr_detail"]
        overfit_gate = assess_overfitting_gate(
            purged_cv=purged_cv_rep,
            pbo_report=pbo_report,
            dsr_report=dsr_rep,
            fdr_q_value=q_val,
            max_pbo=policy.max_pbo,
            min_dsr=policy.min_dsr,
            min_purged_cv_sharpe=policy.min_purged_cv_sharpe,
        )
        rescored = evaluate_strategy(
            res["in_sample"],
            res["out_of_sample"],
            gate=policy,
            overfitting=overfit_gate,
            marginal_contribution=res.get("marginal_contribution"),
        )
        if not funding_history_complete:
            rescored["passed"] = False
            rescored["gate"] = "RESEARCH_ONLY"
            rescored["failures"] = [*rescored["failures"], "FUNDING_HISTORY_INCOMPLETE"]

        enriched = {
            **res,
            "name": spec["name"],
            "evaluation": rescored,
            "overfitting": {
                **overfit_gate,
                "purged_cv": purged_cv_rep,
                "dsr_detail": dsr_rep,
                "pbo_detail": pbo_report,
            },
        }
        evaluated_candidates.append(enriched)

    evaluated_candidates.sort(
        key=lambda item: (
            bool(item["evaluation"]["passed"]),
            float(item["evaluation"]["score"]),
            int(item["out_of_sample"].get("trade_count") or 0),
        ),
        reverse=True,
    )
    return {
        "status": "COMPLETED",
        "trial_count": n_trials,
        "pbo_cscv": pbo_report,
        "multiple_testing": fdr_report,
        "candidates": evaluated_candidates,
        "execution_enabled": False,
        "human_approval_required": True,
    }
