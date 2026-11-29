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


def _cap_and_normalize(raw_weights: list[float], max_single_weight: float) -> list[float]:
    n = len(raw_weights)
    if n == 0:
        return []
    if n == 1:
        return [min(1.0, max_single_weight)]
    effective_cap = max(max_single_weight, 1.0 / n)
    total = math.fsum(max(0.0, w) for w in raw_weights)
    weights = [max(0.0, w) / total for w in raw_weights] if total > 1e-18 else [1.0 / n] * n

    for _ in range(10):
        excess = 0.0
        uncapped_sum = 0.0
        capped = [False] * n
        for i, w in enumerate(weights):
            if w > effective_cap + 1e-12:
                excess += w - effective_cap
                weights[i] = effective_cap
                capped[i] = True
            else:
                uncapped_sum += w
        if excess <= 1e-12 or uncapped_sum <= 1e-12:
            break
        for i in range(n):
            if not capped[i]:
                weights[i] += excess * (weights[i] / uncapped_sum)
    norm = math.fsum(weights)
    return [w / norm for w in weights] if norm > 0 else [1.0 / n] * n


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
    first_time = legs[0].candles[0].close_time
    curve: list[EquityPoint] = [EquityPoint(time=first_time, equity=initial_equity)]
    port_returns: list[float] = []
    rebalance_turnover = 0.0
    rebalance_cost_usd = 0.0
    cost_rate = float(rebalance_cost_bps / BPS_DIVISOR)

    aligned_series: dict[str, list[float]] = {name: [] for name in names}

    for step_idx, ts in enumerate(common_times):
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

        step_ret = 0.0
        post_vals: dict[str, float] = {}
        for name in names:
            r_i = leg_return_by_time[name][ts]
            aligned_series[name].append(r_i)
            w_i = drifted_weights[name]
            step_ret += w_i * r_i
            post_vals[name] = w_i * (1.0 + r_i)

        denom = math.fsum(post_vals.values())
        if denom > 1e-12:
            drifted_weights = {name: post_vals[name] / denom for name in names}

        equity *= 1.0 + step_ret
        port_returns.append(step_ret)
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
        # Equal-buy-and-hold benchmark across leg underlying closes.
        bench = []
        for idx in range(1, min(len(spec.candles) for spec in legs)):
            step_b = statistics.fmean(
                float((spec.candles[idx].close / spec.candles[idx - 1].close) - D("1"))
                for spec in legs
                if spec.candles[idx - 1].close > 0
            )
            bench.append(step_b)
        bench = bench[-len(port_returns) :]
    ab = metrics.net_alpha(port_returns, bench, periods_per_year=ppy)

    # Leave-one-out marginal contribution for every leg.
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
            other_w_sum = math.fsum(current_weights[other] for other in other_names)
            rest_rets = [
                math.fsum(
                    (current_weights[other] / max(other_w_sum, 1e-9)) * aligned_series[other][t]
                    for other in other_names
                )
                for t in range(len(common_times))
            ]
            w_cand = min(0.95, max(0.05, current_weights[name]))
            marginal_by_leg[name] = metrics.marginal_contribution(
                rest_rets,
                cand_rets,
                candidate_weight=w_cand,
                periods_per_year=ppy,
            )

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
