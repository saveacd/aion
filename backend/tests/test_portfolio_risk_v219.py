"""Unit and integration tests for PHASE 06 (v2.19) Portfolio Risk Intelligence."""

from __future__ import annotations

import datetime as dt
import math
from decimal import Decimal as D

import pytest

from aion.risk.engine import (
    IntentKind,
    IntentView,
    ReasonCode,
    RiskContext,
    RiskEngine,
    RiskLimits,
)
from aion.risk.portfolio import (
    PortfolioRiskSnapshot,
    SignedExposure,
    compute_correlation_matrix,
    compute_dynamic_risk_budget,
    compute_liquidation_buffer,
    compute_portfolio_var_es,
    run_portfolio_stress_tests,
)

NOW = dt.datetime(2026, 6, 1, 12, 0, tzinfo=dt.UTC)


def _sample_returns() -> dict[str, list[float]]:
    btc = [0.008 * math.sin(i * 0.25) - (0.045 if i % 23 == 0 else 0.0) for i in range(80)]
    # ETH strongly correlated with BTC, SOL moderately correlated, XAU uncorrelated hedge.
    eth = [0.95 * btc[i] + 0.002 * math.cos(i * 0.4) for i in range(80)]
    sol = [1.15 * btc[i] + 0.004 * math.sin(i * 0.7) for i in range(80)]
    hedge = [-0.6 * btc[i] + 0.001 * math.cos(i * 0.3) for i in range(80)]
    return {"BTCUSDT": btc, "ETHUSDT": eth, "SOLUSDT": sol, "PAXGUSDT": hedge}


def test_portfolio_var_es_and_diversification_benefit() -> None:
    rets = _sample_returns()
    # Unhedged correlated longs vs hedged long+short book.
    concentrated = [
        SignedExposure("BTCUSDT", "LONG", D("1000")),
        SignedExposure("ETHUSDT", "LONG", D("1000")),
    ]
    hedged = [
        SignedExposure("BTCUSDT", "LONG", D("1000")),
        SignedExposure("ETHUSDT", "SHORT", D("1000")),
    ]
    res_conc = compute_portfolio_var_es(concentrated, rets, equity_usd=D("2000"))
    res_hedged = compute_portfolio_var_es(hedged, rets, equity_usd=D("2000"))

    assert res_conc["var_95_usd"] > res_hedged["var_95_usd"] * 3.0
    assert res_conc["es_95_usd"] >= res_conc["var_95_usd"]
    assert res_conc["var_99_usd"] >= res_conc["var_95_usd"]
    assert res_hedged["diversification_ratio"] > 1.5


def test_correlation_matrix_detects_regime_spike_and_hidden_cluster() -> None:
    # First 45 bars low correlation, final 15 bars synchronized crash -> spike!
    s1 = [0.01 * math.sin(i) for i in range(45)] + [-0.03 + 0.002 * (i % 3) for i in range(15)]
    s2 = [0.01 * math.cos(i * 1.7) for i in range(45)] + [-0.031 + 0.0021 * (i % 3) for i in range(15)]
    corr = compute_correlation_matrix({"BTCUSDT": s1, "ETHUSDT": s2}, short_window=15, long_window=60)
    assert corr["short_window_avg_correlation"] > 0.90
    assert corr["correlation_spike_detected"] is True
    assert 1.0 <= corr["effective_uncorrelated_bets"] <= 2.0


def test_stress_testing_and_liquidation_buffer_and_dynamic_budget() -> None:
    exposures = [
        SignedExposure("BTCUSDT", "LONG", D("1500"), strategy_id="trend_v1"),
        SignedExposure("ETHUSDT", "LONG", D("900"), strategy_id="range_v2"),
    ]
    stress = run_portfolio_stress_tests(
        exposures,
        equity_usd=D("1000"),
        used_margin_usd=D("480"),
        return_series_by_symbol=_sample_returns(),
    )
    assert len(stress["scenarios"]) == 5
    assert stress["worst_loss_usd"] > 450.0
    assert stress["survives_maintenance_margin"] is False

    liq = compute_liquidation_buffer(
        equity_usd=D("1000"),
        gross_notional_usd=D("2400"),
        margin_ratio=D("0.25"),
    )
    assert liq["margin_buffer_pct"] == pytest.approx(75.0)
    assert 0.0 < liq["adverse_move_to_liquidation_pct"] < 50.0

    budget = compute_dynamic_risk_budget(
        equity_usd=D("1000"),
        exposures=exposures,
        realized_annual_vol=0.70,
        target_annual_vol=0.35,
        drawdown_pct=10.0,
        max_drawdown_pct=15.0,
        var_95_pct=4.5,
        max_var_95_pct=5.0,
        correlation_spike_detected=True,
        max_total_exposure_usd=D("3000"),
    )
    assert budget["volatility_target_scalar"] == pytest.approx(0.50)
    assert budget["effective_risk_scalar"] < 0.30
    assert "CORRELATION_SPIKE_DERISK" in budget["active_throttles"]
    assert "DRAWDOWN_THROTTLE" in budget["active_throttles"]
    assert "ELEVATED_VAR_THROTTLE" in budget["active_throttles"]
    assert budget["strategy_allocations_usd"]["trend_v1"] == pytest.approx(1500.0)


def test_risk_engine_enforces_hard_portfolio_limits_and_fails_closed_when_unavailable() -> None:
    engine = RiskEngine()
    intent = IntentView(
        intent_id="p-1",
        symbol="ETHUSDT",
        side="BUY",
        position_side="LONG",
        kind=IntentKind.ENTRY,
        notional_usd=D("400"),
        quantity=D("0.2"),
        reference_price=D("2000"),
        requested_leverage=3,
        stop_loss=D("1950"),
        confidence=D("0.85"),
        expires_at=NOW + dt.timedelta(minutes=5),
        mode="PAPER",
    )
    bad_portfolio = PortfolioRiskSnapshot(
        var_95_pct=D("3.0"),
        es_95_pct=D("4.0"),
        projected_var_95_pct=D("8.5"),
        projected_es_95_pct=D("12.0"),
        worst_stress_loss_pct=D("48.0"),
        correlated_cluster_exposure_pct=D("92.0"),
        risk_budget_utilization_pct=D("135.0"),
        liquidation_buffer_pct=D("2.0"),
        service_healthy=True,
    )
    ctx = RiskContext(
        mode="PAPER",
        limits=RiskLimits(),
        allowed_symbols=("BTCUSDT", "ETHUSDT"),
        equity_usd=D("1000"),
        available_balance_usd=D("1000"),
        margin_ratio=D("0.2"),
        market_age_seconds=2.0,
        spread_bps=D("2"),
        exchange_connected=True,
        portfolio_risk=bad_portfolio,
        now=NOW,
    )
    outcome = engine.evaluate(intent, ctx)
    assert not outcome.approved
    assert ReasonCode.PORTFOLIO_VAR_EXCEEDED in outcome.reason_codes
    assert ReasonCode.EXPECTED_SHORTFALL_EXCEEDED in outcome.reason_codes
    assert ReasonCode.STRESS_LOSS_EXCEEDED in outcome.reason_codes
    assert ReasonCode.CORRELATION_CONCENTRATION in outcome.reason_codes
    assert ReasonCode.RISK_BUDGET_EXCEEDED in outcome.reason_codes
    assert ReasonCode.LIQUIDATION_BUFFER_LOW in outcome.reason_codes

    # Unhealthy portfolio risk service must fail closed on ENTRY, never silently approve,
    # while still permitting REDUCE / EXIT!
    unavailable_ctx = RiskContext(
        mode="PAPER",
        limits=RiskLimits(),
        allowed_symbols=("BTCUSDT", "ETHUSDT"),
        equity_usd=D("1000"),
        available_balance_usd=D("1000"),
        margin_ratio=D("0.2"),
        market_age_seconds=2.0,
        spread_bps=D("2"),
        exchange_connected=True,
        portfolio_risk=PortfolioRiskSnapshot(service_healthy=False),
        now=NOW,
    )
    blocked_entry = engine.evaluate(intent, unavailable_ctx)
    assert not blocked_entry.approved
    assert ReasonCode.RISK_ENGINE_UNAVAILABLE in blocked_entry.reason_codes

    exit_intent = IntentView(
        intent_id="p-exit",
        symbol="ETHUSDT",
        side="SELL",
        position_side="LONG",
        kind=IntentKind.REDUCE,
        notional_usd=D("200"),
        quantity=D("0.1"),
        reference_price=D("2000"),
        mode="PAPER",
    )
    assert engine.evaluate(exit_intent, unavailable_ctx).approved


@pytest.mark.asyncio(loop_scope="session")
async def test_portfolio_risk_api_endpoint_returns_var_stress_and_budget(client, auth_headers) -> None:
    resp = await client.get("/api/v1/risk/portfolio", headers=auth_headers)
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert "current_var_es" in payload
    assert "correlation" in payload
    assert "stress_testing" in payload
    assert "dynamic_risk_budget" in payload
    assert "liquidation_buffer" in payload
    assert "limits" in payload

    stress_resp = await client.post(
        "/api/v1/risk/stress-test",
        headers=auth_headers,
        json={
            "equity_usd": "5000",
            "exposures": [
                {"symbol": "BTCUSDT", "position_side": "LONG", "notional_usd": "3000", "strategy_id": "s1"},
                {"symbol": "ETHUSDT", "position_side": "LONG", "notional_usd": "2000", "strategy_id": "s2"},
            ],
        },
    )
    assert stress_resp.status_code == 200, stress_resp.text
    assert len(stress_resp.json()["scenarios"]) == 5
    assert stress_resp.json()["worst_loss_usd"] > 0
