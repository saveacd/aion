"""Regression tests for Batch 2-A audit defects A07-A11 on v2.16.1-dev."""

from __future__ import annotations

import datetime as dt
import math
import uuid
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from aion.quant.backtest import BacktestConfig, PositionState, Signal
from aion.quant.overfitting import assess_overfitting_gate
from aion.quant.portfolio_backtest import (
    AllocationMethod,
    PortfolioLegSpec,
    _cap_and_normalize,
    compute_allocation_weights,
    run_portfolio_backtest,
)
from aion.quant.strategy_research import as_backtest_candles, evaluate_factor_strategy
from aion.risk.portfolio import (
    SignedExposure,
    compute_correlation_matrix,
    compute_portfolio_var_es,
)
from aion.services.strategy_governance import (
    _align_baseline_and_challenger,
    _strategy_matches_symbol,
    run_champion_challenger_arena,
)


def _synthetic_rows(count: int = 200, phase: float = 0.0, offset_hours: int = 0) -> list[SimpleNamespace]:
    base = dt.datetime(2025, 1, 1, tzinfo=dt.UTC) + dt.timedelta(hours=offset_hours)
    rows: list[SimpleNamespace] = []
    price = 100.0
    for i in range(count):
        drift = 0.002 * math.sin(i * 0.11 + phase) + 0.0004
        price = max(10.0, price * (1.0 + drift))
        opened = base + dt.timedelta(hours=i)
        rows.append(
            SimpleNamespace(
                open_time=opened,
                close_time=opened + dt.timedelta(hours=1),
                open=D(f"{price * 0.999:.6f}"),
                high=D(f"{price * 1.003:.6f}"),
                low=D(f"{price * 0.997:.6f}"),
                close=D(f"{price:.6f}"),
                volume=D("2500"),
            )
        )
    return rows


class _AlternatingLeg:
    min_candles = 3

    def __init__(self, invert: bool = False) -> None:
        self.invert = invert

    def on_candle(self, index: int, window, position: PositionState | None) -> Signal:
        if len(window) < 3:
            return Signal.FLAT
        up = window[-1].close > window[-3].close
        if self.invert:
            up = not up
        return Signal.LONG if up else Signal.SHORT


# ---------------------------------------------------------------------------
# A07: Missing PBO leaves overfitting gate PENDING_EVIDENCE (passed=False),
# and evaluate_factor_strategy performs in-fold Purged CV fitting.
# ---------------------------------------------------------------------------


def test_a07_missing_pbo_cannot_pass_overfitting_gate() -> None:
    gate = assess_overfitting_gate(
        purged_cv={"status": "COMPLETED", "mean_oos_sharpe": 1.2, "positive_fold_ratio": 0.8, "leakage_detected": False},
        pbo_report=None,
    )
    assert gate["passed"] is False
    assert gate["status"] == "PENDING_EVIDENCE"
    assert "PBO_EVIDENCE_MISSING" in gate["failures"]


def test_a07_evaluate_factor_strategy_runs_in_fold_purged_cv_and_emits_timestamps() -> None:
    early = dt.datetime(2024, 1, 1, tzinfo=dt.UTC)
    factors = [
        SimpleNamespace(name="mom_8", formula="MOMENTUM", lookback_bars=8, direction="POSITIVE", created_at=early),
        SimpleNamespace(name="ema_12", formula="EMA_SLOPE", lookback_bars=12, direction="POSITIVE", created_at=early),
    ]
    rows = _synthetic_rows(180)
    res = evaluate_factor_strategy(
        factors,
        rows,
        strategy_kind="trend_confirmation",
        weighting_mode="dynamic_icir",
        funding_history_complete=True,
        enforce_overfitting_gate=True,
        pbo_report=None,
    )
    assert res["status"] == "COMPLETED"
    assert res["overfitting"]["purged_cv"]["in_fold_fitted"] is True
    assert res["overfitting"]["passed"] is False
    assert "PBO_EVIDENCE_MISSING" in res["overfitting"]["failures"]
    assert res["evaluation"]["passed"] is False
    assert len(res["oos_bar_returns_by_time"]) == len(res["oos_bar_returns"])


# ---------------------------------------------------------------------------
# A08: Portfolio Sharpe/Sortino/ES/Net Alpha must reflect rebalance fees,
# benchmark aligns by common timestamp, and LOO uses historical weights.
# ---------------------------------------------------------------------------


def test_a08_rebalance_cost_changes_sharpe_sortino_and_net_alpha() -> None:
    candles_a = as_backtest_candles(_synthetic_rows(160, phase=0.0))
    candles_b = as_backtest_candles(_synthetic_rows(160, phase=1.8))
    legs = [
        PortfolioLegSpec("leg_a", candles_a, _AlternatingLeg(False), "BTCUSDT", BacktestConfig(fee_bps=D("4"))),
        PortfolioLegSpec("leg_b", candles_b, _AlternatingLeg(True), "ETHUSDT", BacktestConfig(fee_bps=D("4"))),
    ]
    low_fee = run_portfolio_backtest(
        legs,
        allocation_method=AllocationMethod.INVERSE_VOLATILITY,
        rebalance_every_bars=10,
        rebalance_cost_bps=D("0"),
    )
    high_fee = run_portfolio_backtest(
        legs,
        allocation_method=AllocationMethod.INVERSE_VOLATILITY,
        rebalance_every_bars=10,
        rebalance_cost_bps=D("100"),
    )
    assert low_fee.error is None and high_fee.error is None
    assert high_fee.metrics["total_return"] < low_fee.metrics["total_return"]
    assert high_fee.metrics["sharpe"] < low_fee.metrics["sharpe"]
    assert high_fee.metrics["net_alpha"] < low_fee.metrics["net_alpha"]


# ---------------------------------------------------------------------------
# A09: Custom weights [100, 0] must NOT bypass max_single_weight (0.65).
# ---------------------------------------------------------------------------


def test_a09_custom_weights_respect_single_weight_cap_with_cash_residual() -> None:
    w = compute_allocation_weights(
        {"a": [], "b": []},
        method=AllocationMethod.CUSTOM,
        custom_weights={"a": 100.0, "b": 0.0},
        max_single_weight=0.65,
    )
    assert w["a"] == pytest.approx(0.65, abs=1e-6)
    assert w["b"] == pytest.approx(0.0, abs=1e-6)
    assert sum(w.values()) <= 0.65 + 1e-6

    with pytest.raises(ValueError, match="infeasible"):
        _cap_and_normalize([100.0, 0.0], 0.65, allow_cash_residual=False)


# ---------------------------------------------------------------------------
# A10: Champion filtered by symbol, real health check, independent timestamped baseline.
# ---------------------------------------------------------------------------


def test_a10_symbol_matching_and_timestamp_intersection() -> None:
    btc_strat = SimpleNamespace(symbols=["BTCUSDT"])
    eth_strat = SimpleNamespace(symbols=["ETHUSDT"])
    assert _strategy_matches_symbol(btc_strat, None, "BTCUSDT") is True
    assert _strategy_matches_symbol(eth_strat, None, "BTCUSDT") is False

    base_map = {f"2026-01-01T0{i}:00:00+00:00": 0.01 * i for i in range(1, 8)}
    cand_map = {f"2026-01-01T0{i}:00:00+00:00": 0.02 * i for i in range(3, 9)}
    base_s, cand_s, ok = _align_baseline_and_challenger([base_map], cand_map)
    assert ok is True
    assert len(base_s) == 5  # hours 3..7 only
    assert len(cand_s) == 5


@pytest.mark.asyncio
async def test_a10_arena_filters_champion_by_symbol_and_checks_real_health() -> None:
    user_id = uuid.uuid4()
    eth_id = uuid.uuid4()
    btc_id = uuid.uuid4()
    eth_strat = SimpleNamespace(id=eth_id, user_id=user_id, name="eth-champ", state="ACTIVE", symbols=["ETHUSDT"], active_version_id=None)
    btc_strat = SimpleNamespace(id=btc_id, user_id=user_id, name="btc-champ", state="ACTIVE", symbols=["BTCUSDT"], active_version_id=None)

    class _FakeRes:
        def __init__(self, items):
            self._items = items

        def scalars(self):
            return self

        def all(self):
            return list(self._items)

    class _FakeDb:
        async def execute(self, stmt):
            sql = str(stmt)
            if "FROM strategy_candidates" in sql:
                return _FakeRes([])
            if "FROM strategies" in sql:
                return _FakeRes([eth_strat, btc_strat])
            return _FakeRes([])

        async def get(self, model, pk):
            return None

    unhealthy_ledger = {"max_drawdown_pct": 25.0, "consecutive_losses": 6, "rolling_sharpe": -0.9, "trades": 15}
    with patch(
        "aion.services.strategy_governance.collect_strategy_ledger_metrics",
        AsyncMock(return_value=unhealthy_ledger),
    ):
        arena = await run_champion_challenger_arena(_FakeDb(), user_id=user_id, symbol="BTCUSDT")

    assert arena["champion"]["strategy_id"] == str(btc_id)
    assert arena["champion"]["healthy"] is False


# ---------------------------------------------------------------------------
# A11: VaR and correlation align by UTC timestamp intersection, not array index.
# ---------------------------------------------------------------------------


def test_a11_var_and_correlation_align_by_utc_timestamp_intersection() -> None:
    base = dt.datetime(2026, 6, 1, 0, 0, tzinfo=dt.UTC)
    # BTC has hours 0..29; ETH has hours 1..30 with IDENTICAL returns at identical UTC timestamps
    # (if aligned by index they would be 1-bar out of phase and look uncorrelated!).
    btc_map = {base + dt.timedelta(hours=i): (0.02 if i % 2 == 0 else -0.02) for i in range(30)}
    eth_map = {base + dt.timedelta(hours=i): (0.02 if i % 2 == 0 else -0.02) for i in range(1, 31)}

    corr = compute_correlation_matrix({"BTCUSDT": btc_map, "ETHUSDT": eth_map})
    assert corr["alignment_mode"] == "timestamp_intersection"
    assert corr["matrix"]["BTCUSDT"]["ETHUSDT"] == pytest.approx(1.0, abs=1e-6)

    exposures = [
        SignedExposure("BTCUSDT", "LONG", D("1000")),
        SignedExposure("ETHUSDT", "SHORT", D("1000")),
    ]
    var_res = compute_portfolio_var_es(exposures, {"BTCUSDT": btc_map, "ETHUSDT": eth_map}, equity_usd=D("2000"))
    assert var_res["alignment_mode"] == "timestamp_intersection"
    assert var_res["observations"] == 29
    # Perfect timestamp-aligned hedge -> near-zero VaR
    assert var_res["var_95_usd"] < 1.0

    # Disjoint timestamps -> conservative fallback (observations == 0)
    stale_eth = {base - dt.timedelta(days=5) + dt.timedelta(hours=i): 0.01 for i in range(30)}
    fallback_res = compute_portfolio_var_es(exposures, {"BTCUSDT": btc_map, "ETHUSDT": stale_eth}, equity_usd=D("2000"))
    assert fallback_res["observations"] == 0
    assert fallback_res["var_95_usd"] > 50.0
