"""Portfolio-level quantitative risk intelligence engine (PHASE 06 — v2.19).

Pure, deterministic, side-effect-free calculations for:
* Historical & Parametric Portfolio VaR (95% / 99%)
* Expected Shortfall / CVaR (95% / 99%)
* Multi-asset & multi-strategy Correlation Matrix, Effective Uncorrelated Bets,
  and Correlation Regime Spike detection
* Multi-scenario Stress Testing & Liquidation Buffer analysis
* Dynamic Risk Budgeting, Volatility Targeting, and automatic anomaly de-risking
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

D = Decimal
Z_95 = 1.6448536269514722
Z_99 = 2.3263478740408408


@dataclass(frozen=True, slots=True)
class SignedExposure:
    symbol: str
    position_side: str  # LONG | SHORT
    notional_usd: Decimal
    strategy_id: str | None = None

    @property
    def signed_notional(self) -> float:
        mag = abs(float(self.notional_usd))
        return mag if self.position_side == "LONG" else -mag


@dataclass(frozen=True, slots=True)
class PortfolioRiskSnapshot:
    """Pre-computed portfolio risk telemetry consumed by the pure RiskEngine."""

    var_95_pct: Decimal = D("0")
    es_95_pct: Decimal = D("0")
    projected_var_95_pct: Decimal = D("0")
    projected_es_95_pct: Decimal = D("0")
    worst_stress_loss_pct: Decimal = D("0")
    correlated_cluster_exposure_pct: Decimal = D("0")
    risk_budget_utilization_pct: Decimal = D("0")
    liquidation_buffer_pct: Decimal = D("100")
    volatility_target_scalar: Decimal = D("1")
    correlation_spike_detected: bool = False
    service_healthy: bool = True


def _sample_std(xs: Sequence[float]) -> float:
    n = len(xs)
    if n < 2:
        return 0.0
    m = math.fsum(xs) / n
    var = math.fsum((x - m) ** 2 for x in xs) / (n - 1)
    return math.sqrt(max(0.0, var))


def _pearson(xs: Sequence[float], ys: Sequence[float]) -> float:
    n = min(len(xs), len(ys))
    if n < 3:
        return 0.0
    a, b = xs[-n:], ys[-n:]
    ma = math.fsum(a) / n
    mb = math.fsum(b) / n
    va = math.fsum((x - ma) ** 2 for x in a)
    vb = math.fsum((y - mb) ** 2 for y in b)
    if va <= 1e-18 or vb <= 1e-18:
        return 0.0
    cov = math.fsum((x - ma) * (y - mb) for x, y in zip(a, b, strict=True))
    return max(-1.0, min(1.0, cov / math.sqrt(va * vb)))


def _aggregate_signed_by_symbol(exposures: Sequence[SignedExposure]) -> dict[str, float]:
    by_sym: dict[str, float] = {}
    for exp in exposures:
        by_sym[exp.symbol] = by_sym.get(exp.symbol, 0.0) + exp.signed_notional
    return {sym: val for sym, val in by_sym.items() if abs(val) > 1e-9}


def _is_timestamp_map(series: Any) -> bool:
    return isinstance(series, Mapping)


def _aligned_pair_returns(
    s1: Sequence[float | Decimal] | Mapping[Any, float | Decimal],
    s2: Sequence[float | Decimal] | Mapping[Any, float | Decimal],
    *,
    window: int,
) -> tuple[list[float], list[float]]:
    """Align two return streams by UTC timestamp intersection when keyed by time (A11)."""
    if _is_timestamp_map(s1) and _is_timestamp_map(s2):
        common = sorted(set(s1.keys()) & set(s2.keys()))
        if window > 0:
            common = common[-window:]
        return [float(s1[ts]) for ts in common], [float(s2[ts]) for ts in common]
    a = [float(x) for x in (s1.values() if _is_timestamp_map(s1) else s1)]
    b = [float(x) for x in (s2.values() if _is_timestamp_map(s2) else s2)]
    return a[-window:], b[-window:]


def _aligned_multi_returns(
    return_series_by_symbol: Mapping[str, Sequence[float | Decimal] | Mapping[Any, float | Decimal]],
    symbols: Sequence[str],
) -> tuple[dict[str, list[float]], str]:
    """Align multiple symbol return series by UTC timestamp intersection when available (A11)."""
    if not symbols:
        return {}, "empty"
    all_maps = all(_is_timestamp_map(return_series_by_symbol.get(sym)) for sym in symbols)
    if all_maps:
        common = sorted(set.intersection(*(set(return_series_by_symbol[sym].keys()) for sym in symbols)))  # type: ignore[union-attr]
        return (
            {sym: [float(return_series_by_symbol[sym][ts]) for ts in common] for sym in symbols},  # type: ignore[index]
            "timestamp_intersection",
        )
    # Mixed or positional sequence fallback (legacy unit tests).
    seqs = {
        sym: [
            float(x)
            for x in (
                [return_series_by_symbol[sym][ts] for ts in sorted(return_series_by_symbol[sym].keys())]  # type: ignore[union-attr]
                if _is_timestamp_map(return_series_by_symbol.get(sym))
                else return_series_by_symbol.get(sym, ())
            )
        ]
        for sym in symbols
    }
    min_len = min((len(v) for v in seqs.values()), default=0)
    return {sym: seqs[sym][-min_len:] if min_len > 0 else [] for sym in symbols}, "positional"


def compute_correlation_matrix(
    return_series_by_symbol: Mapping[str, Sequence[float | Decimal]],
    *,
    short_window: int = 15,
    long_window: int = 60,
) -> dict[str, Any]:
    """Compute full correlation matrix, diversification metrics, and regime spikes."""
    symbols = sorted(return_series_by_symbol.keys())
    k = len(symbols)
    if k == 0:
        return {
            "symbols": [],
            "matrix": {},
            "max_pairwise_correlation": 0.0,
            "avg_pairwise_correlation": 0.0,
            "short_window_avg_correlation": 0.0,
            "correlation_spike_delta": 0.0,
            "correlation_spike_detected": False,
            "effective_uncorrelated_bets": 0.0,
        }

    matrix: dict[str, dict[str, float]] = {sym: {} for sym in symbols}
    off_diag_long: list[float] = []
    off_diag_short: list[float] = []
    frob_sq = 0.0
    alignment_mode = (
        "timestamp_intersection"
        if all(_is_timestamp_map(return_series_by_symbol[sym]) for sym in symbols)
        else "positional"
    )

    for i, s1 in enumerate(symbols):
        for j, s2 in enumerate(symbols):
            if i == j:
                matrix[s1][s2] = 1.0
                frob_sq += 1.0
            else:
                a_long, b_long = _aligned_pair_returns(
                    return_series_by_symbol[s1],
                    return_series_by_symbol[s2],
                    window=long_window,
                )
                r_long = _pearson(a_long, b_long)
                matrix[s1][s2] = round(r_long, 6)
                frob_sq += r_long * r_long
                if i < j:
                    off_diag_long.append(r_long)
                    a_short, b_short = _aligned_pair_returns(
                        return_series_by_symbol[s1],
                        return_series_by_symbol[s2],
                        window=short_window,
                    )
                    if len(a_short) >= short_window and len(b_short) >= short_window:
                        off_diag_short.append(_pearson(a_short, b_short))

    max_corr = max(off_diag_long) if off_diag_long else 0.0
    avg_long = statistics.fmean(off_diag_long) if off_diag_long else 0.0
    avg_short = statistics.fmean(off_diag_short) if off_diag_short else avg_long
    spike_delta = avg_short - avg_long
    spike_detected = bool(k >= 2 and avg_short >= 0.78 and spike_delta >= 0.18)
    # Participation ratio Tr(C)^2 / Tr(C^2) = k^2 / sum_{i,j} C_{ij}^2 in [1, k].
    effective_bets = (k * k) / max(frob_sq, 1.0)

    return {
        "symbols": symbols,
        "matrix": matrix,
        "max_pairwise_correlation": round(max_corr, 6),
        "avg_pairwise_correlation": round(avg_long, 6),
        "short_window_avg_correlation": round(avg_short, 6),
        "correlation_spike_delta": round(spike_delta, 6),
        "correlation_spike_detected": spike_detected,
        "effective_uncorrelated_bets": round(effective_bets, 4),
        "alignment_mode": alignment_mode,
    }


def compute_portfolio_var_es(
    exposures: Sequence[SignedExposure],
    return_series_by_symbol: Mapping[str, Sequence[float | Decimal]],
    *,
    equity_usd: Decimal,
    periods_per_year: int = 365,
    conservative_default_bar_vol: float = 0.025,
) -> dict[str, Any]:
    """Compute 95% and 99% Historical + Parametric VaR and Expected Shortfall."""
    eq = max(float(equity_usd), 0.0)
    by_sym = _aggregate_signed_by_symbol(exposures)
    if not by_sym or eq <= 0.0:
        return {
            "var_95_usd": 0.0,
            "var_99_usd": 0.0,
            "es_95_usd": 0.0,
            "es_99_usd": 0.0,
            "var_95_pct": 0.0,
            "es_95_pct": 0.0,
            "annualized_volatility": 0.0,
            "diversification_ratio": 1.0,
            "observations": 0,
        }

    present = [sym for sym in by_sym if len(return_series_by_symbol.get(sym, ())) >= 10]
    aligned_all, alignment_mode = _aligned_multi_returns(return_series_by_symbol, present) if len(present) == len(by_sym) else ({}, "fallback")
    min_len = min((len(v) for v in aligned_all.values()), default=0) if aligned_all else 0
    if len(present) == len(by_sym) and min_len >= 10:
        aligned = aligned_all
        pnl_series = [
            math.fsum(by_sym[sym] * aligned[sym][t] for sym in present)
            for t in range(min_len)
        ]
        sorted_pnl = sorted(pnl_series)
        idx_95 = max(0, math.ceil(min_len * 0.05) - 1)
        idx_99 = max(0, math.ceil(min_len * 0.01) - 1)
        hist_var_95 = max(0.0, -sorted_pnl[idx_95])
        hist_var_99 = max(0.0, -sorted_pnl[idx_99])

        tail_95_n = max(1, math.ceil(min_len * 0.05))
        tail_99_n = max(1, math.ceil(min_len * 0.01))
        es_95 = max(0.0, -(math.fsum(sorted_pnl[:tail_95_n]) / tail_95_n))
        es_99 = max(0.0, -(math.fsum(sorted_pnl[:tail_99_n]) / tail_99_n))

        port_std_usd = _sample_std(pnl_series)
        param_var_95 = Z_95 * port_std_usd
        param_var_99 = Z_99 * port_std_usd
        var_95 = max(hist_var_95, param_var_95)
        var_99 = max(hist_var_99, param_var_99)
        es_95 = max(es_95, var_95)
        es_99 = max(es_99, var_99)

        undiversified_std = math.fsum(abs(by_sym[sym]) * _sample_std(aligned[sym]) for sym in present)
        div_ratio = undiversified_std / port_std_usd if port_std_usd > 1e-9 else 1.0
        ann_vol = (port_std_usd / eq) * math.sqrt(max(1, periods_per_year))
        obs_count = min_len
    else:
        # Conservative fallback when return history for an open symbol is missing:
        # assume full positive correlation across gross notional!
        gross_usd = math.fsum(abs(v) for v in by_sym.values())
        port_std_usd = gross_usd * conservative_default_bar_vol
        var_95 = Z_95 * port_std_usd
        var_99 = Z_99 * port_std_usd
        es_95 = 2.063 * port_std_usd  # Normal 95% ES multiplier
        es_99 = 2.665 * port_std_usd
        div_ratio = 1.0
        ann_vol = (port_std_usd / eq) * math.sqrt(max(1, periods_per_year))
        obs_count = 0

    return {
        "var_95_usd": round(var_95, 4),
        "var_99_usd": round(var_99, 4),
        "es_95_usd": round(es_95, 4),
        "es_99_usd": round(es_99, 4),
        "var_95_pct": round((var_95 / eq) * 100.0, 4),
        "es_95_pct": round((es_95 / eq) * 100.0, 4),
        "annualized_volatility": round(ann_vol, 6),
        "diversification_ratio": round(div_ratio, 4),
        "observations": obs_count,
        "alignment_mode": alignment_mode,
    }


def compute_correlated_cluster_exposure_pct(
    exposures: Sequence[SignedExposure],
    correlation_matrix: Mapping[str, Mapping[str, float]],
    *,
    equity_usd: Decimal,
    corr_threshold: float = 0.70,
) -> float:
    """Measure the largest effective directional cluster across correlated assets."""
    eq = float(equity_usd)
    if eq <= 0.0 or not exposures:
        return 0.0
    by_sym = _aggregate_signed_by_symbol(exposures)
    if not by_sym:
        return 0.0
    symbols = list(by_sym.keys())
    worst_cluster_usd = 0.0
    for anchor in symbols:
        anchor_val = by_sym[anchor]
        anchor_sign = 1.0 if anchor_val >= 0 else -1.0
        cluster_usd = abs(anchor_val)
        for peer in symbols:
            if peer == anchor:
                continue
            corr = float((correlation_matrix.get(anchor) or {}).get(peer, 0.75))
            peer_val = by_sym[peer]
            peer_sign = 1.0 if peer_val >= 0 else -1.0
            effective_corr = corr * anchor_sign * peer_sign
            if effective_corr >= corr_threshold:
                cluster_usd += abs(peer_val) * effective_corr
        worst_cluster_usd = max(worst_cluster_usd, cluster_usd)
    return round((worst_cluster_usd / eq) * 100.0, 4)


def run_portfolio_stress_tests(
    exposures: Sequence[SignedExposure],
    *,
    equity_usd: Decimal,
    used_margin_usd: Decimal = D("0"),
    min_margin_buffer_ratio: Decimal = D("0.15"),
    return_series_by_symbol: Mapping[str, Sequence[float | Decimal]] | None = None,
) -> dict[str, Any]:
    """Evaluate deterministic extreme market shock scenarios on the portfolio."""
    eq = max(float(equity_usd), 0.0)
    by_sym = _aggregate_signed_by_symbol(exposures)
    gross_usd = math.fsum(abs(v) for v in by_sym.values())
    net_usd = math.fsum(by_sym.values())

    if eq <= 0.0 or gross_usd <= 0.0:
        return {
            "scenarios": [],
            "worst_scenario": None,
            "worst_loss_usd": 0.0,
            "worst_loss_pct": 0.0,
            "survives_maintenance_margin": True,
        }

    vols: dict[str, float] = {}
    for sym in by_sym:
        raw_ser = (return_series_by_symbol or {}).get(sym, ())
        ser = [float(x) for x in (raw_ser.values() if _is_timestamp_map(raw_ser) else raw_ser)]
        vols[sym] = max(0.03, _sample_std(ser)) if len(ser) >= 5 else 0.05

    slippage_haircut = gross_usd * 0.0030  # 30 bps crisis liquidity haircut
    scenarios_raw = [
        (
            "CRASH_MINUS_20PCT",
            net_usd * (-0.20) - slippage_haircut,
        ),
        (
            "SHORT_SQUEEZE_PLUS_25PCT",
            net_usd * 0.25 - slippage_haircut,
        ),
        (
            "VOL_CORR_CONTAGION_3SIGMA",
            -math.fsum(abs(by_sym[s]) * 3.0 * vols[s] * 0.95 for s in by_sym) - slippage_haircut,
        ),
        (
            "FUNDING_EXTREME_150BPS",
            -gross_usd * 0.015,
        ),
        (
            "FLASH_WICK_15PCT_ADVERSE",
            -abs(net_usd) * 0.15 - gross_usd * 0.02,
        ),
    ]

    maint_floor_usd = max(
        gross_usd * 0.015,
        float(used_margin_usd) * (1.0 + float(min_margin_buffer_ratio)),
    )
    scenarios: list[dict[str, Any]] = []
    worst_name = scenarios_raw[0][0]
    worst_loss_usd = 0.0

    for name, pnl in scenarios_raw:
        loss_usd = max(0.0, -pnl)
        post_eq = eq + pnl
        scenarios.append({
            "scenario": name,
            "pnl_usd": round(pnl, 2),
            "loss_usd": round(loss_usd, 2),
            "loss_pct": round((loss_usd / eq) * 100.0, 4),
            "post_shock_equity_usd": round(post_eq, 2),
            "breaches_margin_buffer": post_eq <= maint_floor_usd,
        })
        if loss_usd >= worst_loss_usd:
            worst_loss_usd = loss_usd
            worst_name = name

    survives = all(not s["breaches_margin_buffer"] and s["post_shock_equity_usd"] > 0 for s in scenarios)
    return {
        "scenarios": scenarios,
        "worst_scenario": worst_name,
        "worst_loss_usd": round(worst_loss_usd, 4),
        "worst_loss_pct": round((worst_loss_usd / eq) * 100.0, 4),
        "survives_maintenance_margin": survives,
    }


def compute_liquidation_buffer(
    *,
    equity_usd: Decimal,
    gross_notional_usd: Decimal,
    margin_ratio: Decimal | None,
    maintenance_margin_rate: Decimal = D("0.01"),
) -> dict[str, Any]:
    """Compute portfolio distance to maintenance-margin liquidation."""
    eq = float(equity_usd)
    gross = float(gross_notional_usd)
    if eq <= 0.0:
        return {"margin_buffer_pct": 0.0, "adverse_move_to_liquidation_pct": 0.0}
    if gross <= 0.0:
        return {"margin_buffer_pct": 100.0, "adverse_move_to_liquidation_pct": 100.0}

    maint_usd = gross * float(maintenance_margin_rate)
    if margin_ratio is not None:
        margin_buffer_pct = max(0.0, (1.0 - float(margin_ratio)) * 100.0)
    else:
        margin_buffer_pct = max(0.0, ((eq - maint_usd) / eq) * 100.0)
    adverse_move_pct = max(0.0, ((eq - maint_usd) / gross) * 100.0)
    return {
        "margin_buffer_pct": round(margin_buffer_pct, 4),
        "adverse_move_to_liquidation_pct": round(min(100.0, adverse_move_pct), 4),
    }


def compute_dynamic_risk_budget(
    *,
    equity_usd: Decimal,
    exposures: Sequence[SignedExposure],
    realized_annual_vol: float,
    target_annual_vol: float = 0.35,
    drawdown_pct: float = 0.0,
    max_drawdown_pct: float = 15.0,
    var_95_pct: float = 0.0,
    max_var_95_pct: float = 5.0,
    correlation_spike_detected: bool = False,
    max_total_exposure_usd: Decimal = D("3000"),
) -> dict[str, Any]:
    """Compute Volatility Targeting scalar, anomaly de-risking haircut, and
    per-strategy risk budget utilization.
    """
    eq = float(equity_usd)
    if realized_annual_vol > 1e-6:
        vol_scalar = max(0.15, min(1.0, target_annual_vol / realized_annual_vol))
    else:
        vol_scalar = 1.0

    anomaly_haircut = 1.0
    reasons: list[str] = []
    if correlation_spike_detected:
        anomaly_haircut *= 0.65
        reasons.append("CORRELATION_SPIKE_DERISK")
    if max_drawdown_pct > 0 and drawdown_pct >= 0.5 * max_drawdown_pct:
        dd_ratio = min(1.0, drawdown_pct / max_drawdown_pct)
        anomaly_haircut *= max(0.25, 1.0 - 0.75 * dd_ratio)
        reasons.append("DRAWDOWN_THROTTLE")
    if max_var_95_pct > 0 and var_95_pct >= 0.8 * max_var_95_pct:
        anomaly_haircut *= 0.70
        reasons.append("ELEVATED_VAR_THROTTLE")

    effective_scalar = round(max(0.10, min(1.0, vol_scalar * anomaly_haircut)), 4)
    effective_exposure_cap_usd = round(float(max_total_exposure_usd) * effective_scalar, 2)

    gross_usd = math.fsum(abs(float(e.notional_usd)) for e in exposures)
    utilization_pct = (
        (gross_usd / effective_exposure_cap_usd) * 100.0
        if effective_exposure_cap_usd > 0
        else (100.0 if gross_usd > 0 else 0.0)
    )

    by_strategy: dict[str, float] = {}
    for exp in exposures:
        key = exp.strategy_id or "unassigned"
        by_strategy[key] = by_strategy.get(key, 0.0) + abs(float(exp.notional_usd))

    return {
        "target_annual_volatility": target_annual_vol,
        "realized_annual_volatility": round(realized_annual_vol, 6),
        "volatility_target_scalar": round(vol_scalar, 4),
        "anomaly_haircut": round(anomaly_haircut, 4),
        "effective_risk_scalar": effective_scalar,
        "effective_max_exposure_usd": effective_exposure_cap_usd,
        "gross_exposure_usd": round(gross_usd, 2),
        "risk_budget_utilization_pct": round(utilization_pct, 4),
        "strategy_allocations_usd": {k: round(v, 2) for k, v in by_strategy.items()},
        "strategy_shares_pct": {
            k: round((v / eq) * 100.0, 4) if eq > 0 else 0.0 for k, v in by_strategy.items()
        },
        "active_throttles": reasons,
    }


def evaluate_portfolio_intelligence(
    exposures: Sequence[SignedExposure],
    return_series_by_symbol: Mapping[str, Sequence[float | Decimal]],
    *,
    equity_usd: Decimal,
    used_margin_usd: Decimal = D("0"),
    margin_ratio: Decimal | None = None,
    drawdown_pct: Decimal = D("0"),
    max_drawdown_pct: Decimal = D("15"),
    max_total_exposure_usd: Decimal = D("3000"),
    max_var_95_pct: Decimal = D("5"),
    target_annual_vol: float = 0.35,
    proposed_intent: SignedExposure | None = None,
    periods_per_year: int = 365,
) -> dict[str, Any]:
    """Assemble full current and projected portfolio risk report + engine snapshot."""
    corr = compute_correlation_matrix(return_series_by_symbol)
    current_var = compute_portfolio_var_es(
        exposures,
        return_series_by_symbol,
        equity_usd=equity_usd,
        periods_per_year=periods_per_year,
    )
    projected_exposures = [*exposures, proposed_intent] if proposed_intent is not None else list(exposures)
    projected_var = compute_portfolio_var_es(
        projected_exposures,
        return_series_by_symbol,
        equity_usd=equity_usd,
        periods_per_year=periods_per_year,
    )
    cluster_pct = compute_correlated_cluster_exposure_pct(
        projected_exposures,
        corr["matrix"],
        equity_usd=equity_usd,
    )
    stress = run_portfolio_stress_tests(
        projected_exposures,
        equity_usd=equity_usd,
        used_margin_usd=used_margin_usd,
        return_series_by_symbol=return_series_by_symbol,
    )
    projected_gross = sum((abs(e.notional_usd) for e in projected_exposures), D("0"))
    liq = compute_liquidation_buffer(
        equity_usd=equity_usd,
        gross_notional_usd=projected_gross,
        margin_ratio=margin_ratio,
    )
    budget = compute_dynamic_risk_budget(
        equity_usd=equity_usd,
        exposures=projected_exposures,
        realized_annual_vol=float(current_var["annualized_volatility"]),
        target_annual_vol=target_annual_vol,
        drawdown_pct=float(drawdown_pct),
        max_drawdown_pct=float(max_drawdown_pct),
        var_95_pct=float(current_var["var_95_pct"]),
        max_var_95_pct=float(max_var_95_pct),
        correlation_spike_detected=bool(corr["correlation_spike_detected"]),
        max_total_exposure_usd=max_total_exposure_usd,
    )

    snapshot = PortfolioRiskSnapshot(
        var_95_pct=D(str(current_var["var_95_pct"])),
        es_95_pct=D(str(current_var["es_95_pct"])),
        projected_var_95_pct=D(str(projected_var["var_95_pct"])),
        projected_es_95_pct=D(str(projected_var["es_95_pct"])),
        worst_stress_loss_pct=D(str(stress["worst_loss_pct"])),
        correlated_cluster_exposure_pct=D(str(cluster_pct)),
        risk_budget_utilization_pct=D(str(budget["risk_budget_utilization_pct"])),
        liquidation_buffer_pct=D(str(liq["adverse_move_to_liquidation_pct"])),
        volatility_target_scalar=D(str(budget["effective_risk_scalar"])),
        correlation_spike_detected=bool(corr["correlation_spike_detected"]),
        service_healthy=True,
    )
    return {
        "current_var_es": current_var,
        "projected_var_es": projected_var,
        "correlation": corr,
        "correlated_cluster_exposure_pct": cluster_pct,
        "stress_testing": stress,
        "liquidation_buffer": liq,
        "dynamic_risk_budget": budget,
        "snapshot": snapshot,
    }
