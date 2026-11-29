"""Multi-strategy and multi-asset cost-aware portfolio backtester (v2.17-B).

Combines multiple ``StrategyLike`` legs (across distinct strategy rules and/or
symbols) on aligned bar close timestamps, enforces bounded capital allocation
weights without lookahead, charges explicit rebalancing turnover costs, and
computes portfolio-level risk/return metrics plus leave-one-out marginal
contributions.
"""

from __future__ import annotations

import datetime as dt
import math
import statistics
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum
from typing import Any

from aion.quant import metrics
from aion.quant.backtest import BacktestConfig, BacktestResult, EquityPoint, StrategyLike, run_backtest
from aion.quant.candles import Candle

D = Decimal
BPS_DIVISOR = D("10000")


class AllocationMethod(StrEnum):
    EQUAL_WEIGHT = "equal_weight"
    INVERSE_VOLATILITY = "inverse_volatility"
    RISK_PARITY = "risk_parity"
    CUSTOM = "custom"


@dataclass(frozen=True, slots=True)
class PortfolioLegSpec:
    name: str
    candles: Sequence[Candle]
    strategy: StrategyLike
    symbol: str = "BTCUSDT"
    config: BacktestConfig = field(default_factory=BacktestConfig)
    custom_weight: float | None = None


@dataclass(slots=True)
class PortfolioBacktestResult:
    equity_curve: list[EquityPoint] = field(default_factory=list)
    weights: dict[str, float] = field(default_factory=dict)
    leg_metrics: dict[str, dict[str, Any]] = field(default_factory=dict)
    marginal_contributions: dict[str, dict[str, float | None]] = field(default_factory=dict)
    metrics: dict[str, Any] = field(default_factory=dict)
    error: str | None = None


def _cap_and_normalize(
    raw_weights: list[float],
    max_single_weight: float,
    *,
    allow_cash_residual: bool = True,
) -> list[float]:
    """Enforce strict per-leg weight cap without re-normalizing above the cap (A09).

    Any excess that cannot be absorbed by positive uncapped legs remains uninvested
    as cash (``sum(weights) <= 1.0``) when ``allow_cash_residual=True``, or raises
    ``ValueError`` when full investment is infeasible under ``max_single_weight``.
    """
    n = len(raw_weights)
    if n == 0:
        return []
    if not (0.0 < max_single_weight <= 1.0):
        raise ValueError("max_single_weight must be in (0, 1]")
    if n == 1:
        w0 = min(1.0, max_single_weight)
        if not allow_cash_residual and w0 < 1.0 - 1e-9:
            raise ValueError("infeasible weight cap for single-leg portfolio")
        return [w0]

    cleaned = [max(0.0, float(w)) for w in raw_weights]
    total = math.fsum(cleaned)
    weights = [w / total for w in cleaned] if total > 1e-18 else [1.0 / n] * n

    for _ in range(20):
        excess = 0.0
        uncapped_positive_sum = 0.0
        capped = [False] * n
        for i, w in enumerate(weights):
            if w > max_single_weight + 1e-12:
                excess += w - max_single_weight
                weights[i] = max_single_weight
                capped[i] = True
            elif w > 1e-12 and w < max_single_weight - 1e-12:
                uncapped_positive_sum += w
        if excess <= 1e-12:
            break
        if uncapped_positive_sum <= 1e-12:
            # Remaining excess cannot be redistributed without violating the cap or
            # inventing weight on explicitly zero-weighted legs -> leave as cash residual.
            break
        for i in range(n):
            if not capped[i] and weights[i] > 1e-12 and weights[i] < max_single_weight - 1e-12:
                weights[i] += excess * (weights[i] / uncapped_positive_sum)

    # Final hard clamp guarantees no floating-point overshoot above max_single_weight.
    weights = [min(max_single_weight, max(0.0, w)) for w in weights]
    allocated = math.fsum(weights)
    if allocated > 1.0 + 1e-9:
        weights = [w / allocated for w in weights]
        allocated = math.fsum(weights)
    if not allow_cash_residual and allocated < 1.0 - 1e-6:
        raise ValueError(
            f"infeasible portfolio weight cap ({max_single_weight}): max allocatable={allocated:.6f}"
        )
    return weights


def compute_allocation_weights(
    leg_returns: Mapping[str, Sequence[float | Decimal]],
    *,
    method: AllocationMethod | str = AllocationMethod.INVERSE_VOLATILITY,
    custom_weights: Mapping[str, float] | None = None,
    max_single_weight: float = 0.65,
) -> dict[str, float]:
    """Compute bounded non-negative portfolio weights strictly from supplied history."""
    names = list(leg_returns.keys())
    n = len(names)
    if n == 0:
        return {}
    mode = AllocationMethod(method)
    if mode is AllocationMethod.EQUAL_WEIGHT:
        capped = _cap_and_normalize([1.0] * n, max_single_weight)
        return {name: round(w, 6) for name, w in zip(names, capped, strict=True)}

    if mode is AllocationMethod.CUSTOM:
        raw = [max(0.0, float((custom_weights or {}).get(name, 1.0))) for name in names]
        capped = _cap_and_normalize(raw, max_single_weight)
        return {name: round(w, 6) for name, w in zip(names, capped, strict=True)}

    series = [[float(x) for x in leg_returns[name]] for name in names]
    min_len = min((len(s) for s in series), default=0)
    if min_len < 3:
        capped = _cap_and_normalize([1.0] * n, max_single_weight)
        return {name: round(w, 6) for name, w in zip(names, capped, strict=True)}

    aligned = [s[-min_len:] for s in series]
    vols: list[float] = []
    for s in aligned:
        mean = math.fsum(s) / len(s)
        var = math.fsum((x - mean) ** 2 for x in s) / max(1, len(s) - 1)
        vols.append(max(1e-6, math.sqrt(max(0.0, var))))

    if mode is AllocationMethod.INVERSE_VOLATILITY:
        inv = [1.0 / v for v in vols]
        capped = _cap_and_normalize(inv, max_single_weight)
        return {name: round(w, 6) for name, w in zip(names, capped, strict=True)}

    # Iterative Equal Risk Contribution (Risk Parity) on sample covariance matrix.
    means = [math.fsum(s) / min_len for s in aligned]
    cov = [[0.0] * n for _ in range(n)]
    for i in range(n):
        for j in range(i, n):
            c = math.fsum(
                (aligned[i][t] - means[i]) * (aligned[j][t] - means[j]) for t in range(min_len)
            ) / max(1, min_len - 1)
            if i == j:
                c = max(c, 1e-10)
            cov[i][j] = c
            cov[j][i] = c

    w = [1.0 / v for v in vols]
    s_w = math.fsum(w)
    w = [x / s_w for x in w]
    for _ in range(40):
        sigma_w = [math.fsum(cov[i][j] * w[j] for j in range(n)) for i in range(n)]
        port_var = max(1e-12, math.fsum(w[i] * sigma_w[i] for i in range(n)))
        target_rc = port_var / n
        next_w: list[float] = []
        for i in range(n):
            mrc = max(1e-10, sigma_w[i])
            updated = 0.5 * w[i] + 0.5 * (target_rc / mrc)
            next_w.append(max(1e-6, updated))
        norm = math.fsum(next_w)
        w = [x / norm for x in next_w]

    capped = _cap_and_normalize(w, max_single_weight)
    return {name: round(val, 6) for name, val in zip(names, capped, strict=True)}


def _estimate_capacity_usd(candles: Sequence[Candle], participation: Decimal = D("0.01")) -> float:
    notionals = sorted(float(c.close * c.volume * participation) for c in candles if c.close > 0 and c.volume > 0)
    if not notionals:
        return 0.0
    p10_idx = max(0, int(len(notionals) * 0.10) - 1)
    return notionals[p10_idx]


def run_portfolio_backtest(
    legs: Sequence[PortfolioLegSpec],
    *,
    initial_equity: Decimal = D("10000"),
    allocation_method: AllocationMethod | str = AllocationMethod.INVERSE_VOLATILITY,
    warmup_bars_for_weights: int = 30,
    rebalance_every_bars: int = 24,
    rebalance_cost_bps: Decimal = D("4"),
    max_single_weight: float = 0.65,
    benchmark_returns: Sequence[float | Decimal] | None = None,
) -> PortfolioBacktestResult:
    """Execute a multi-strategy / multi-asset cost-aware portfolio backtest."""
    if not legs:
        return PortfolioBacktestResult(error="no portfolio legs supplied")
    if initial_equity <= 0:
        raise ValueError("initial_equity must be > 0")
    if rebalance_every_bars < 1:
        raise ValueError("rebalance_every_bars must be >= 1")
    if rebalance_cost_bps < 0:
        raise ValueError("rebalance_cost_bps must be >= 0")

    leg_results: dict[str, BacktestResult] = {}
    leg_return_by_time: dict[str, dict[dt.datetime, float]] = {}
    leg_capacity: dict[str, float] = {}
    leg_trading_cost: dict[str, Decimal] = {}
    leg_trades_all = []

    for spec in legs:
        if spec.name in leg_results:
            return PortfolioBacktestResult(error=f"duplicate leg name: {spec.name}")
        res = run_backtest(spec.candles, spec.strategy, spec.config)
        if res.error:
            return PortfolioBacktestResult(error=f"leg {spec.name}: {res.error}")
        leg_results[spec.name] = res
        eq_points = res.equity_curve
        ret_map: dict[dt.datetime, float] = {}
        for prev_pt, cur_pt in zip(eq_points, eq_points[1:], strict=False):
            if prev_pt.equity > 0:
                ret_map[cur_pt.time] = float((cur_pt.equity / prev_pt.equity) - D("1"))
        leg_return_by_time[spec.name] = ret_map
        leg_capacity[spec.name] = _estimate_capacity_usd(
            spec.candles, min(D("0.01"), spec.config.max_volume_participation)
        )
        leg_trading_cost[spec.name] = sum((t.fees + max(D("0"), t.funding_paid) for t in res.trades), D("0"))
        leg_trades_all.extend(res.trades)

    common_times = sorted(
        set.intersection(*(set(ret_map.keys()) for ret_map in leg_return_by_time.values()))
    )
    if len(common_times) < 5:
        return PortfolioBacktestResult(error="insufficient aligned bar timestamps across legs")

    names = [spec.name for spec in legs]
    custom_map = {spec.name: spec.custom_weight for spec in legs if spec.custom_weight is not None}
    n_legs = len(names)

    # Start equal-weight until warmup_bars_for_weights causal history is observed
    # (unless CUSTOM or EQUAL_WEIGHT is requested).
    mode = AllocationMethod(allocation_method)
    if mode in (AllocationMethod.EQUAL_WEIGHT, AllocationMethod.CUSTOM):
        current_weights = compute_allocation_weights(
            {name: [] for name in names},
            method=mode,
            custom_weights=custom_map,
            max_single_weight=max_single_weight,
        )
    else:
        eq_capped = _cap_and_normalize([1.0] * n_legs, max_single_weight)
        current_weights = {name: eq_capped[i] for i, name in enumerate(names)}

    drifted_weights = dict(current_weights)
    equity = float(initial_equity)
    first_time = common_times[0]
    curve: list[EquityPoint] = [EquityPoint(time=first_time, equity=initial_equity)]
    port_returns: list[float] = []
    rebalance_turnover = 0.0
    rebalance_cost_usd = 0.0
    cost_rate = float(rebalance_cost_bps / BPS_DIVISOR)

    aligned_series: dict[str, list[float]] = {name: [] for name in names}
    step_weight_history: list[dict[str, float]] = []
    step_rebalance_cost_fracs: list[float] = []

    for step_idx, ts in enumerate(common_times):
        prev_equity = equity
        step_cost_frac = 0.0
        if (
            step_idx > 0
            and step_idx % rebalance_every_bars == 0
            and mode not in (AllocationMethod.EQUAL_WEIGHT, AllocationMethod.CUSTOM)
            and step_idx >= warmup_bars_for_weights
        ):
            target_weights = compute_allocation_weights(
                aligned_series,
                method=mode,
                custom_weights=custom_map,
                max_single_weight=max_single_weight,
            )
            traded_weight = math.fsum(abs(target_weights[name] - drifted_weights[name]) for name in names)
            step_cost_frac = traded_weight * cost_rate
            rebalance_turnover += traded_weight
            rebalance_cost_usd += equity * step_cost_frac
            equity *= max(0.0, 1.0 - step_cost_frac)
            drifted_weights = dict(target_weights)
            current_weights = dict(target_weights)
        elif step_idx > 0 and step_idx % rebalance_every_bars == 0:
            traded_weight = math.fsum(abs(current_weights[name] - drifted_weights[name]) for name in names)
            step_cost_frac = traded_weight * cost_rate
            rebalance_turnover += traded_weight
            rebalance_cost_usd += equity * step_cost_frac
            equity *= max(0.0, 1.0 - step_cost_frac)
            drifted_weights = dict(current_weights)

        step_weight_history.append(dict(drifted_weights))
        step_rebalance_cost_fracs.append(step_cost_frac)

        step_ret = 0.0
        post_vals: dict[str, float] = {}
        cash_weight = max(0.0, 1.0 - math.fsum(drifted_weights.values()))
        for name in names:
            r_i = leg_return_by_time[name][ts]
            aligned_series[name].append(r_i)
            w_i = drifted_weights[name]
            step_ret += w_i * r_i
            post_vals[name] = w_i * (1.0 + r_i)

        denom = cash_weight + math.fsum(post_vals.values())
        if denom > 1e-12:
            drifted_weights = {name: post_vals[name] / denom for name in names}

        equity *= 1.0 + step_ret
        # Net-of-rebalance-cost return drives Sharpe, Sortino, ES, and Net Alpha (A08).
        net_step_ret = (equity / prev_equity) - 1.0 if prev_equity > 1e-12 else 0.0
        port_returns.append(net_step_ret)
        curve.append(EquityPoint(time=ts, equity=D(f"{max(equity, 1e-8):.8f}")))

    ppy = int(leg_results[names[0]].metrics.get("periods_per_year") or 365)
    eq_decimals = [pt.equity for pt in curve]
    dd_pct, _, _ = metrics.max_drawdown(eq_decimals)
    sr = metrics.sharpe(port_returns, periods_per_year=ppy)
    so = metrics.sortino(port_returns, periods_per_year=ppy)
    cal = metrics.calmar(eq_decimals, periods_per_year=ppy)
    es = metrics.expected_shortfall(port_returns, alpha=0.05)

    if benchmark_returns is not None:
        bench = [float(x) for x in benchmark_returns]
    else:
        # Equal-buy-and-hold benchmark aligned strictly on common_times (A08).
        close_ret_by_leg: dict[str, dict[dt.datetime, float]] = {}
        for spec in legs:
            cmap: dict[dt.datetime, float] = {}
            for idx in range(1, len(spec.candles)):
                prev_c = spec.candles[idx - 1].close
                if prev_c > 0:
                    cmap[spec.candles[idx].close_time] = float((spec.candles[idx].close / prev_c) - D("1"))
            close_ret_by_leg[spec.name] = cmap
        bench = []
        for ts in common_times:
            vals = [close_ret_by_leg[spec.name][ts] for spec in legs if ts in close_ret_by_leg[spec.name]]
            bench.append(statistics.fmean(vals) if vals else 0.0)
    ab = metrics.net_alpha(port_returns, bench, periods_per_year=ppy)

    # Leave-one-out marginal contribution using actual bar-by-bar historical weights
    # and actual rebalance costs (A08).
    marginal_by_leg: dict[str, dict[str, float | None]] = {}
    for name in names:
        cand_rets = aligned_series[name]
        if n_legs == 1:
            marginal_by_leg[name] = {
                "baseline_sharpe": 0.0,
                "blended_sharpe": sr,
                "sharpe_delta": sr,
                "return_delta": float(metrics.total_return(eq_decimals) or 0.0),
                "es_delta": es,
                "correlation": 0.0,
            }
        else:
            other_names = [other for other in names if other != name]
            rest_rets: list[float] = []
            prev_rest_weights: dict[str, float] | None = None
            for t in range(len(common_times)):
                w_hist = step_weight_history[t]
                raw_other = {o: w_hist[o] for o in other_names}
                other_sum = math.fsum(raw_other.values())
                if other_sum > 1e-12:
                    # Rescale remaining legs up to total invested weight without exceeding cap.
                    invested_target = min(1.0, math.fsum(w_hist.values()))
                    scale = min(invested_target / other_sum, max_single_weight / max(raw_other.values()))
                    rest_w = {o: raw_other[o] * scale for o in other_names}
                else:
                    rest_w = {o: 0.0 for o in other_names}
                rest_cost = 0.0
                if prev_rest_weights is not None and t > 0 and t % rebalance_every_bars == 0:
                    rest_traded = math.fsum(abs(rest_w[o] - prev_rest_weights[o]) for o in other_names)
                    rest_cost = rest_traded * cost_rate
                gross_rest = math.fsum(rest_w[o] * aligned_series[o][t] for o in other_names)
                net_rest = (1.0 - rest_cost) * (1.0 + gross_rest) - 1.0
                rest_rets.append(net_rest)
                prev_rest_weights = rest_w

            rest_sr = metrics.sharpe(rest_rets, periods_per_year=ppy)
            rest_es = metrics.expected_shortfall(rest_rets, alpha=0.05)
            # Compute correlation between rest-of-portfolio and candidate leg
            n_obs = len(rest_rets)
            mean_r = math.fsum(rest_rets) / n_obs
            mean_c = math.fsum(cand_rets) / n_obs
            var_r = math.fsum((x - mean_r) ** 2 for x in rest_rets)
            var_c = math.fsum((y - mean_c) ** 2 for y in cand_rets)
            corr_rc = (
                math.fsum((x - mean_r) * (y - mean_c) for x, y in zip(rest_rets, cand_rets, strict=True))
                / math.sqrt(var_r * var_c)
                if var_r > 1e-18 and var_c > 1e-18
                else 0.0
            )
            rest_total = 1.0
            for r in rest_rets:
                rest_total *= 1.0 + r
            port_total = 1.0
            for r in port_returns:
                port_total *= 1.0 + r
            marginal_by_leg[name] = {
                "baseline_sharpe": round(rest_sr, 6) if rest_sr is not None else None,
                "blended_sharpe": round(sr, 6) if sr is not None else None,
                "sharpe_delta": round(sr - rest_sr, 6) if (sr is not None and rest_sr is not None) else None,
                "return_delta": round((port_total - 1.0) - (rest_total - 1.0), 6),
                "es_delta": round(es - rest_es, 6) if (es is not None and rest_es is not None) else None,
                "correlation": round(max(-1.0, min(1.0, corr_rc)), 6),
            }

    weighted_leg_cost = sum(
        float(leg_trading_cost[name]) * current_weights[name] for name in names
    )
    leg_turnover = sum(
        (metrics.turnover_ratio(leg_results[name].trades, spec.config.initial_equity) or 0.0)
        * current_weights[name]
        for name, spec in zip(names, legs, strict=True)
    )
    portfolio_capacity = min(
        (leg_capacity[name] / max(current_weights[name], 0.05) for name in names),
        default=0.0,
    )

    summary_metrics: dict[str, Any] = {
        "total_return": metrics.total_return(eq_decimals),
        "annualized_volatility": metrics.annualized_volatility(port_returns, ppy),
        "sharpe": sr,
        "sortino": so,
        "calmar": cal,
        "max_drawdown_pct": dd_pct,
        "profit_factor": metrics.profit_factor(leg_trades_all),
        "expected_shortfall": es,
        "turnover": round(leg_turnover + rebalance_turnover, 6),
        "rebalance_turnover": round(rebalance_turnover, 6),
        "capacity_usd": round(portfolio_capacity, 2),
        "trading_cost_usd": round(weighted_leg_cost + rebalance_cost_usd, 4),
        "net_alpha": ab["alpha"],
        "beta": ab["beta"],
        "leg_count": n_legs,
        "aligned_bars": len(common_times),
        "periods_per_year": ppy,
    }
    return PortfolioBacktestResult(
        equity_curve=curve,
        weights=current_weights,
        leg_metrics={name: dict(leg_results[name].metrics) for name in names},
        marginal_contributions=marginal_by_leg,
        metrics=summary_metrics,
    )
