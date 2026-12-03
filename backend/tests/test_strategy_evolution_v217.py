"""Comprehensive tests for PHASE 04 (v2.17-B/C) Strategy Evolution, Portfolio
Backtesting, Champion–Challenger Arena, and Decay Auto-Rollback.
"""

from __future__ import annotations

import datetime as dt
import math
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from aion.quant.backtest import BacktestConfig, PositionState, Signal
from aion.quant.candles import Candle
from aion.quant.portfolio_backtest import (
    AllocationMethod,
    PortfolioLegSpec,
    compute_allocation_weights,
    run_portfolio_backtest,
)
from aion.quant.strategy_evolution import (
    build_strategy_evolution,
    detect_strategy_decay,
    evaluate_champion_challenger,
)
from aion.quant.strategy_research import (
    as_backtest_candles,
    evaluate_factor_strategy,
    optimize_factor_combination,
    search_constrained_strategy_candidates,
)


def _synthetic_rows(count: int = 260, phase: float = 0.0) -> list[SimpleNamespace]:
    base = dt.datetime(2024, 1, 1, tzinfo=dt.UTC)
    rows: list[SimpleNamespace] = []
    price = 100.0
    for i in range(count):
        drift = 0.0012 * math.sin(i * 0.08 + phase) + 0.0005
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


class _SimpleTrendLeg:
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


def test_factor_combination_prunes_collinear_factors_and_prevents_holdout_leakage() -> None:
    rows = _synthetic_rows(240)
    candles = as_backtest_candles(rows)
    early = dt.datetime(2023, 6, 1, tzinfo=dt.UTC)
    factors = [
        SimpleNamespace(name="mom_8", formula="MOMENTUM", lookback_bars=8, direction="POSITIVE", created_at=early),
        # Duplicate formula/lookback -> Spearman == 1.0 -> should be pruned when >=2 distinct remain.
        SimpleNamespace(name="mom_8_dup", formula="MOMENTUM", lookback_bars=8, direction="POSITIVE", created_at=early),
        SimpleNamespace(name="vol_12", formula="VOLATILITY_RATIO", lookback_bars=12, direction="NEGATIVE", created_at=early),
    ]
    combo_a = optimize_factor_combination(factors, candles, train_end=160)
    assert combo_a["signals"]
    assert sum(combo_a["weights"].values()) == pytest.approx(1.0, abs=1e-4)
    assert "mom_8_dup" in combo_a["pruned"]

    # Mutate future holdout candles after train_end=160 and verify IS weights stay identical!
    mutated_candles = list(candles[:160]) + [
        Candle(
            open_time=c.open_time,
            open=c.open * D("3"),
            high=c.high * D("3"),
            low=c.low * D("3"),
            close=c.close * D("3"),
            volume=c.volume,
            interval_seconds=c.interval_seconds,
        )
        for c in candles[160:]
    ]
    combo_b = optimize_factor_combination(factors, mutated_candles, train_end=160)
    assert combo_a["weights"] == combo_b["weights"]


def test_constrained_parameter_search_computes_pbo_purged_cv_and_fdr() -> None:
    early = dt.datetime(2023, 6, 1, tzinfo=dt.UTC)
    factors = [
        SimpleNamespace(name="mom_8", formula="MOMENTUM", lookback_bars=8, direction="POSITIVE", created_at=early),
        SimpleNamespace(name="ema_12", formula="EMA_SLOPE", lookback_bars=12, direction="POSITIVE", created_at=early),
        SimpleNamespace(name="rsi_14", formula="RSI_DEVIATION", lookback_bars=14, direction="POSITIVE", created_at=early),
    ]
    rows = _synthetic_rows(260)
    search = search_constrained_strategy_candidates(
        factors,
        rows,
        funding_history_complete=True,
        portfolio_baseline_returns=[0.0002 * ((-1) ** i) for i in range(60)],
    )
    assert search["status"] == "COMPLETED"
    assert search["trial_count"] == 8
    assert search["pbo_cscv"]["status"] == "COMPLETED"
    assert 0.0 <= search["pbo_cscv"]["pbo"] <= 1.0
    assert len(search["multiple_testing"]["bh_q_values"]) == 8
    assert len(search["candidates"]) == 8
    assert all(c["execution_enabled"] is False for c in search["candidates"])

    # Also verify regime_adaptive_blend and asymmetric_long_short directly.
    for kind in ("regime_adaptive_blend", "asymmetric_long_short"):
        res = evaluate_factor_strategy(
            factors,
            rows,
            strategy_kind=kind,
            weighting_mode="dynamic_icir",
            funding_history_complete=True,
        )
        assert res["status"] == "COMPLETED"
        assert res["overfitting"]["purged_cv"]["status"] == "COMPLETED"
        assert "expected_shortfall" in res["out_of_sample"]
        assert "net_alpha" in res["out_of_sample"]


def test_multi_strategy_portfolio_backtest_allocations_and_marginal_contributions() -> None:
    candles_btc = as_backtest_candles(_synthetic_rows(180, phase=0.0))
    candles_eth = as_backtest_candles(_synthetic_rows(180, phase=1.3))

    legs = [
        PortfolioLegSpec(
            name="btc_trend",
            symbol="BTCUSDT",
            candles=candles_btc,
            strategy=_SimpleTrendLeg(invert=False),
            config=BacktestConfig(fee_bps=D("4"), slippage_bps=D("2")),
        ),
        PortfolioLegSpec(
            name="eth_counter",
            symbol="ETHUSDT",
            candles=candles_eth,
            strategy=_SimpleTrendLeg(invert=True),
            config=BacktestConfig(fee_bps=D("4"), slippage_bps=D("2")),
        ),
    ]
    for method in (AllocationMethod.EQUAL_WEIGHT, AllocationMethod.INVERSE_VOLATILITY, AllocationMethod.RISK_PARITY):
        res = run_portfolio_backtest(
            legs,
            allocation_method=method,
            rebalance_every_bars=20,
            rebalance_cost_bps=D("4"),
        )
        assert res.error is None
        assert len(res.equity_curve) > 100
        assert sum(res.weights.values()) == pytest.approx(1.0, abs=1e-4)
        assert "btc_trend" in res.marginal_contributions
        assert "eth_counter" in res.marginal_contributions
        assert res.metrics["trading_cost_usd"] >= 0
        assert res.metrics["capacity_usd"] > 0

    # Verify inverse volatility assigns higher weight to the lower-volatility leg.
    w = compute_allocation_weights(
        {"low_vol": [0.001, -0.001, 0.0012, -0.0008, 0.001], "high_vol": [0.04, -0.05, 0.06, -0.04, 0.03]},
        method=AllocationMethod.INVERSE_VOLATILITY,
        max_single_weight=0.85,
    )
    assert w["low_vol"] > w["high_vol"]


def test_champion_challenger_and_decay_detector_logic() -> None:
    evo = build_strategy_evolution(
        {"composite_signal": 0.65, "factor_count": 3, "bias": "BULLISH"},
        {"label": "TRENDING"},
        include_extended_families=True,
    )
    assert len(evo["candidate_strategies"]) == 5

    champion = {"strategy_id": "champ-1", "score": 0.25, "healthy": True}
    challengers = [
        {
            "candidate_id": "weak-overfit",
            "name": "weak-overfit",
            "evaluation": {"passed": True, "score": 0.45},
            "overfitting": {"pbo": 0.75},
            "oos_bar_returns": [0.01, 0.01, -0.005, 0.012, 0.008, 0.009],
        },
        {
            "candidate_id": "strong-challenger",
            "name": "strong-challenger",
            "evaluation": {"passed": True, "score": 0.38},
            "overfitting": {"pbo": 0.18},
            "oos_bar_returns": [0.012, 0.015, 0.004, 0.011, 0.009, 0.014, 0.01],
        },
    ]
    arena = evaluate_champion_challenger(
        champion,
        challengers,
        portfolio_returns=[0.002, -0.003, 0.004, -0.002, 0.003, -0.001, 0.002],
    )
    assert arena["recommended_action"] == "PROMOTE_TO_GOVERNANCE"
    assert arena["winner"]["candidate_id"] == "strong-challenger"
    assert arena["execution_enabled"] is False

    decay = detect_strategy_decay({"max_drawdown_pct": 18.5, "consecutive_losses": 6, "trades": 25})
    assert decay["decayed"] is True
    assert "MAX_DRAWDOWN_BREACHED" in decay["triggers"]


@pytest.mark.asyncio(loop_scope="session")
async def test_decay_governance_rolls_back_to_prior_approved_version_or_suspends(client, auth_headers, login, observed_research_candidate) -> None:
    from conftest import _create_user

    await _create_user("reviewer_v217", "Aion-Reviewer-Passw0rd!", is_admin=True)
    reviewer_headers = await login("reviewer_v217", "Aion-Reviewer-Passw0rd!")
    await client.put(
        "/api/v1/risk/policy",
        headers=auth_headers,
        json={"max_leverage": 5, "max_drawdown_pct": 15, "max_consecutive_losses": 4},
    )

    strat_resp = await client.post(
        "/api/v1/strategies",
        headers=auth_headers,
        json={"name": "EvolutionAlpha", "symbols": ["BTCUSDT"], "interval": "1h"},
    )
    assert strat_resp.status_code == 201, strat_resp.text
    strat_id = strat_resp.json()["id"]

    evidence = {
        "max_leverage": 2,
        "max_position_notional_usd": 500,
        "max_drawdown_pct": 8,
        "stop_loss_pct": 3,
        "paper_max_drawdown_pct": 6,
        "paper_observation_days": 20,
        "paper_trade_count": 35,
        "oos_passed": True,
        "paper_pnl_positive": True,
        "funding_costs_included": True,
        "slippage_costs_included": True,
        "pbo": 0.22,
    }
    candidate, _ = await observed_research_candidate("1h")
    v1 = (
        await client.post(
            f"/api/v1/strategies/{strat_id}/versions",
            headers=auth_headers,
            json={"research_candidate_id": str(candidate.id), "risk_assumptions": evidence},
        )
    ).json()
    for state in ("BACKTEST", "PAPER", "SHADOW"):
        r = await client.post(f"/api/v1/strategies/{strat_id}/state", headers=auth_headers, json={"state": state})
        assert r.status_code == 200
    assert (
        await client.post(
            f"/api/v1/strategies/{strat_id}/state",
            headers=reviewer_headers,
            json={"state": "APPROVED", "version_id": v1["id"]},
        )
    ).status_code == 200
    assert (
        await client.post(
            f"/api/v1/strategies/{strat_id}/state",
            headers=auth_headers,
            json={"state": "ACTIVE", "version_id": v1["id"]},
        )
    ).status_code == 200

    # Decay when v1 is the ONLY approved version -> suspends strategy!
    decay_1 = await client.post(
        f"/api/v1/strategies/{strat_id}/decay-check",
        headers=auth_headers,
        json={"use_ledger_metrics": False, "max_drawdown_pct": 19.0, "trades": 20},
    )
    assert decay_1.status_code == 200, decay_1.text
    assert decay_1.json()["action"] == "SUSPENDED_NO_FALLBACK_VERSION"
    assert decay_1.json()["state"] == "SUSPENDED"

    # Create v2, approve it via a second strategy flow or rollback/reactivate, then test v2 -> v1 auto-rollback:
    strat2 = (
        await client.post(
            "/api/v1/strategies",
            headers=auth_headers,
            json={"name": "EvolutionBeta", "symbols": ["BTCUSDT"], "interval": "1h"},
        )
    ).json()
    sid2 = strat2["id"]
    ver_a = (
        await client.post(
            f"/api/v1/strategies/{sid2}/versions",
            headers=auth_headers,
            json={"research_candidate_id": str(candidate.id), "risk_assumptions": evidence},
        )
    ).json()
    ver_b = (
        await client.post(
            f"/api/v1/strategies/{sid2}/versions",
            headers=auth_headers,
            json={"params": {"thr": 0.25}, "risk_assumptions": evidence},
        )
    ).json()
    for state in ("BACKTEST", "PAPER", "SHADOW"):
        await client.post(f"/api/v1/strategies/{sid2}/state", headers=auth_headers, json={"state": state})
    # Approve ver_a, suspend->shadow not needed: approve ver_a on SHADOW -> APPROVED, then create approval on ver_b via rollback/state:
    await client.post(
        f"/api/v1/strategies/{sid2}/state",
        headers=reviewer_headers,
        json={"state": "APPROVED", "version_id": ver_a["id"]},
    )
    await client.post(
        f"/api/v1/strategies/{sid2}/state",
        headers=auth_headers,
        json={"state": "ACTIVE", "version_id": ver_a["id"]},
    )
    # Mark ver_b approved via DB session and switch active_version_id to ver_b, then trigger decay!
    from aion.core.db import get_sessionmaker
    from aion.models.trading import Strategy, StrategyVersion

    async with get_sessionmaker()() as session:
        vb_row = await session.get(StrategyVersion, ver_b["id"])
        vb_row.is_approved = True
        s_row = await session.get(Strategy, sid2)
        s_row.active_version_id = vb_row.id
        await session.commit()

    decay_2 = await client.post(
        f"/api/v1/strategies/{sid2}/decay-check",
        headers=auth_headers,
        json={"use_ledger_metrics": False, "consecutive_losses": 6, "trades": 22},
    )
    assert decay_2.status_code == 200, decay_2.text
    body2 = decay_2.json()
    assert body2["action"] == "ROLLED_BACK_TO_APPROVED_VERSION"
    assert body2["active_version_id"] == ver_a["id"]
    assert body2["state"] == "ACTIVE"

    arena_resp = await client.get("/api/v1/research-lab/arena?symbol=BTCUSDT", headers=auth_headers)
    assert arena_resp.status_code == 200, arena_resp.text
    assert arena_resp.json()["champion_id"] == sid2
