"""Regression tests for Batch 1 audit defects A01-A06 on v2.16.1-dev."""

from __future__ import annotations

import datetime as dt
import subprocess
import uuid
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from aion.exchange.venue import (
    MarketRiskIsolationRegistry,
    StrategyBudgetRequest,
    allocate_multi_strategy_budgets,
    allocation_key,
)
from aion.quant.backtest import Candle, Signal
from aion.quant.strategy_research import _FactorConsensusStrategy, resolve_strategy_signal
from aion.risk.engine import (
    IntentKind,
    IntentView,
    ReasonCode,
    RiskContext,
    RiskEngine,
    RiskLimits,
)
from aion.risk.portfolio import PortfolioRiskSnapshot
from aion.services.paper_observer import paper_signal_for

D = Decimal


def _ranging_candles(count: int = 40) -> list[Candle]:
    start = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)
    candles: list[Candle] = []
    for i in range(count):
        # Oscillating flat range -> RANGING regime
        price = D("100") + (D("0.5") if i % 2 == 0 else D("-0.5"))
        candles.append(
            Candle(
                open_time=start + dt.timedelta(hours=i),
                open=price,
                high=price + D("0.4"),
                low=price - D("0.4"),
                close=price,
                volume=D("1000"),
                interval_seconds=3600,
            )
        )
    return candles


# ---------------------------------------------------------------------------
# A01: First entry (empty book) and limit order amendment must invoke
# portfolio risk service and fail closed when portfolio service errors,
# while EXIT / REDUCE remain allowed.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a01_first_entry_invokes_portfolio_risk_and_fails_closed() -> None:
    from aion.risk import service as risk_service

    intent = SimpleNamespace(
        id=uuid.uuid4(),
        symbol="BTCUSDT",
        side="BUY",
        position_side="LONG",
        intent_type="ENTRY",
        notional_usd=D("500"),
        quantity=None,
        entry_price=D("50000"),
        requested_leverage=2,
        stop_loss=D("49000"),
        take_profit=D("52000"),
        confidence=D("0.8"),
        expires_at=dt.datetime.now(dt.UTC) + dt.timedelta(minutes=5),
        mode="PAPER",
        user_id=uuid.uuid4(),
        strategy_id=None,
        rejection_code=None,
        rejection_detail=None,
    )
    empty_book_ctx = RiskContext(
        mode="PAPER",
        equity_usd=D("10000"),
        available_balance_usd=D("10000"),
        open_positions=(),
        market_age_seconds=5.0,
        data_quality_ok=True,
        exchange_connected=True,
        now=dt.datetime.now(dt.UTC),
    )
    fake_db = SimpleNamespace(add=lambda obj: None, flush=AsyncMock())

    with (
        patch.object(risk_service, "build_context", AsyncMock(return_value=(empty_book_ctx, RiskLimits()))),
        patch.object(risk_service, "_market_snapshot", AsyncMock(return_value=SimpleNamespace(last_price=D("50000")))),
        patch.object(risk_service, "build_portfolio_risk_report", AsyncMock(side_effect=RuntimeError("boom"))),
    ):
        decision = await risk_service.evaluate_intent(fake_db, intent)

    assert decision.approved is False
    assert str(ReasonCode.RISK_ENGINE_UNAVAILABLE) in decision.reason_codes


@pytest.mark.asyncio
async def test_a01_amendment_invokes_portfolio_risk_and_audits_rejection() -> None:
    from aion.risk import service as risk_service

    original = SimpleNamespace(
        id=uuid.uuid4(),
        symbol="BTCUSDT",
        side="BUY",
        position_side="LONG",
        intent_type="ENTRY",
        notional_usd=D("500"),
        quantity=D("0.01"),
        entry_price=D("50000"),
        requested_leverage=2,
        stop_loss=D("49000"),
        take_profit=D("52000"),
        confidence=D("0.8"),
        expires_at=dt.datetime.now(dt.UTC) + dt.timedelta(minutes=5),
        mode="TESTNET",
        user_id=uuid.uuid4(),
        strategy_id=None,
    )
    ctx = RiskContext(
        mode="TESTNET",
        equity_usd=D("10000"),
        available_balance_usd=D("10000"),
        open_positions=(),
        market_age_seconds=5.0,
        data_quality_ok=True,
        exchange_connected=True,
        now=dt.datetime.now(dt.UTC),
    )
    added: list[object] = []
    fake_db = SimpleNamespace(add=added.append, flush=AsyncMock())

    with (
        patch.object(risk_service, "build_context", AsyncMock(return_value=(ctx, RiskLimits()))),
        patch.object(
            risk_service,
            "build_portfolio_risk_report",
            AsyncMock(side_effect=RuntimeError("portfolio down")),
        ),
    ):
        outcome = await risk_service.evaluate_amendment(
            fake_db,
            SimpleNamespace(),
            original,
            price=D("50100"),
            remaining=D("0.01"),
        )

    assert outcome.approved is False
    assert ReasonCode.RISK_ENGINE_UNAVAILABLE in outcome.reason_codes
    assert any(getattr(obj, "code", None) == "AMENDMENT_REJECTED" for obj in added)


def test_a01_exit_and_reduce_remain_allowed_when_portfolio_service_unhealthy() -> None:
    engine = RiskEngine()
    ctx = RiskContext(
        mode="TESTNET",
        equity_usd=D("10000"),
        available_balance_usd=D("10000"),
        portfolio_risk=PortfolioRiskSnapshot(service_healthy=False),
        venue_isolated_reason="VENUE_ISOLATED:EXCHANGE_ERRORS",
        now=dt.datetime.now(dt.UTC),
    )
    exit_intent = IntentView(
        intent_id="exit-1",
        symbol="BTCUSDT",
        side="SELL",
        position_side="LONG",
        kind=IntentKind.EXIT,
        notional_usd=D("500"),
        mode="TESTNET",
    )
    reduce_intent = IntentView(
        intent_id="reduce-1",
        symbol="BTCUSDT",
        side="SELL",
        position_side="LONG",
        kind=IntentKind.REDUCE,
        notional_usd=D("250"),
        mode="TESTNET",
    )
    assert engine.evaluate(exit_intent, ctx).approved is True
    assert engine.evaluate(reduce_intent, ctx).approved is True


# ---------------------------------------------------------------------------
# A02: Backtest and PAPER must produce identical direction in RANGING regime
# for regime_adaptive_blend (positive signal -> SHORT in both).
# ---------------------------------------------------------------------------


def test_a02_backtest_and_paper_match_direction_in_ranging_regime() -> None:
    candles = _ranging_candles(40)
    signals = {c.open_time: 0.65 for c in candles}
    strat = _FactorConsensusStrategy(signals=signals, kind="regime_adaptive_blend", threshold=0.20)

    bt_signal = strat.on_candle(35, candles[:36], None)
    shared_signal = resolve_strategy_signal(
        candles[:36], signals, kind="regime_adaptive_blend", threshold=0.20
    )
    paper_side = paper_signal_for(
        "regime_adaptive_blend",
        [0.65, 0.65],
        0.20,
        window=candles[:36],
        signals=signals,
    )

    assert bt_signal is Signal.SHORT
    assert shared_signal is Signal.SHORT
    assert paper_side == "SHORT"


# ---------------------------------------------------------------------------
# A04: scripts/restore.sh syntax & explicit mode guard (no silent host fallback)
# ---------------------------------------------------------------------------


def test_a04_restore_script_syntax_and_no_silent_host_fallback() -> None:
    script = Path(__file__).resolve().parents[2] / "scripts" / "restore.sh"
    assert script.is_file()
    syntax = subprocess.run(["/bin/bash", "-n", str(script)], capture_output=True, text=True, check=False)  # noqa: S603
    assert syntax.returncode == 0, syntax.stderr

    body = script.read_text(encoding="utf-8")
    assert "_restore_staging_" in body
    assert "--exit-on-error" in body
    assert "RENAME TO" in body
    assert "禁止自动回退到宿主机" in body


# ---------------------------------------------------------------------------
# A05: Venue isolation blocks new ENTRY risk while allowing EXIT/REDUCE
# ---------------------------------------------------------------------------


def test_a05_isolated_venue_blocks_entry_allows_reduce_and_healthy_venue_passes() -> None:
    engine = RiskEngine()
    entry_intent = IntentView(
        intent_id="entry-1",
        symbol="BTCUSDT",
        side="BUY",
        position_side="LONG",
        kind=IntentKind.ENTRY,
        notional_usd=D("500"),
        reference_price=D("50000"),
        requested_leverage=2,
        stop_loss=D("49500"),
        confidence=D("0.8"),
        mode="TESTNET",
    )
    isolated_ctx = RiskContext(
        mode="TESTNET",
        equity_usd=D("10000"),
        available_balance_usd=D("10000"),
        market_age_seconds=5.0,
        data_quality_ok=True,
        exchange_connected=True,
        venue_id="binance_usdm",
        venue_isolated_reason="VENUE_ISOLATED:TIMEOUT",
        now=dt.datetime.now(dt.UTC),
    )
    healthy_ctx = RiskContext(
        mode="TESTNET",
        equity_usd=D("10000"),
        available_balance_usd=D("10000"),
        market_age_seconds=5.0,
        data_quality_ok=True,
        exchange_connected=True,
        venue_id="binance_usdm",
        venue_isolated_reason=None,
        now=dt.datetime.now(dt.UTC),
    )
    isolated_res = engine.evaluate(entry_intent, isolated_ctx)
    assert isolated_res.approved is False
    assert ReasonCode.VENUE_ISOLATED in isolated_res.reason_codes
    assert isolated_res.is_hard_block is True

    healthy_res = engine.evaluate(entry_intent, healthy_ctx)
    assert healthy_res.approved is True


# ---------------------------------------------------------------------------
# A06: Strict budget conservation (no rounding over-allocation), current_exposure
# deduction, and composite cross-market allocation keys.
# ---------------------------------------------------------------------------


def test_a06_six_equal_splits_strictly_conserve_budget_and_loss() -> None:
    reqs = [
        StrategyBudgetRequest(
            strategy_id=f"strat-{i}",
            venue_id="binance_usdm",
            symbol="BTCUSDT",
            priority_score=1.0,
            requested_exposure_usd=D("50"),
        )
        for i in range(6)
    ]
    res = allocate_multi_strategy_budgets(
        reqs,
        account_max_exposure_usd=D("100"),
        account_daily_loss_limit_usd=D("10"),
    )
    assert D(res["total_allocated_exposure_usd"]) <= D("100.00")
    assert D(res["total_allocated_daily_loss_usd"]) <= D("10.00")
    assert len(res["allocations"]) == 6


def test_a06_cross_market_same_strategy_id_does_not_overwrite_and_counts_current_exposure() -> None:
    reqs = [
        StrategyBudgetRequest(
            strategy_id="alpha-1",
            venue_id="binance_usdm",
            symbol="BTCUSDT",
            priority_score=1.0,
            requested_exposure_usd=D("50"),
            current_exposure_usd=D("10"),
        ),
        StrategyBudgetRequest(
            strategy_id="alpha-1",
            venue_id="binance_spot",
            symbol="BTCUSDT",
            priority_score=1.0,
            requested_exposure_usd=D("50"),
            current_exposure_usd=D("10"),
        ),
    ]
    registry = MarketRiskIsolationRegistry()
    res = allocate_multi_strategy_budgets(
        reqs,
        account_max_exposure_usd=D("100"),
        account_daily_loss_limit_usd=D("20"),
        venue_registry=registry,
    )
    k_usdm = allocation_key("alpha-1", "binance_usdm", "BTCUSDT")
    k_spot = allocation_key("alpha-1", "binance_spot", "BTCUSDT")
    assert k_usdm in res["allocations"]
    assert k_spot in res["allocations"]
    # 100 max - 20 current = 80 available -> 40 each
    assert D(res["available_exposure_usd"]) == D("80.00")
    assert D(res["total_allocated_exposure_usd"]) == D("80.00")
    assert D(res["total_allocated_exposure_usd"]) + D(res["total_current_exposure_usd"]) <= D("100.00")


# ---------------------------------------------------------------------------
# A03: Retrying decay rollback must NOT suspend the restored fallback version,
# and stale expected_version_id must be a no-op.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a03_retry_rollback_is_idempotent_and_preserves_restored_version() -> None:
    from aion.services.strategy_governance import enforce_strategy_decay_governance

    user_id = uuid.uuid4()
    strat_id = uuid.uuid4()
    v1_id = uuid.uuid4()
    v2_id = uuid.uuid4()

    strategy = SimpleNamespace(
        id=strat_id, user_id=user_id, state="ACTIVE", active_version_id=v2_id, name="alpha"
    )
    v1 = SimpleNamespace(id=v1_id, strategy_id=strat_id, version=1, is_approved=True)
    v2 = SimpleNamespace(id=v2_id, strategy_id=strat_id, version=2, is_approved=True)
    approvals: list[object] = []

    class _FakeScalarResult:
        def __init__(self, items):
            self._items = items

        def scalars(self):
            return self

        def all(self):
            return list(self._items)

    class _FakeDb:
        def __init__(self) -> None:
            self._scalar_calls = 0

        async def scalar(self, stmt):
            text_sql = str(stmt)
            if "FROM strategies" in text_sql:
                return strategy
            if "FROM strategy_versions" in text_sql:
                # prior_approved query: version < current_version.version
                return v1 if strategy.active_version_id == v2_id else None
            return None

        async def get(self, model, pk):
            if pk == v1_id:
                return v1
            if pk == v2_id:
                return v2
            return None

        async def execute(self, stmt):
            text_sql = str(stmt)
            if "FROM strategy_versions" in text_sql:
                return _FakeScalarResult([v1_id, v2_id])
            if "FROM strategy_approvals" in text_sql:
                return _FakeScalarResult(list(reversed(approvals)))
            return _FakeScalarResult([])

        def add(self, obj):
            approvals.append(obj)

        async def flush(self):
            return None

    db = _FakeDb()
    payload = {"max_drawdown_pct": 22.0, "consecutive_losses": 6, "rolling_sharpe": -0.8, "trades": 12}

    # First call rolls back v2 -> v1
    first = await enforce_strategy_decay_governance(
        db, strategy_id=strat_id, user_id=user_id, live_metrics=payload
    )
    assert first["status"] == "ENFORCED"
    assert first["action"] == "ROLLED_BACK_TO_APPROVED_VERSION"
    assert strategy.active_version_id == v1_id
    assert strategy.state == "ACTIVE"

    # Exact retry must NOT suspend v1!
    retry = await enforce_strategy_decay_governance(
        db, strategy_id=strat_id, user_id=user_id, live_metrics=payload
    )
    assert retry["status"] == "ALREADY_ENFORCED"
    assert retry["idempotent_replay"] is True
    assert strategy.active_version_id == v1_id
    assert strategy.state == "ACTIVE"

    # Stale expected_version_id (v2) must be a no-op
    stale = await enforce_strategy_decay_governance(
        db,
        strategy_id=strat_id,
        user_id=user_id,
        live_metrics={"max_drawdown_pct": 30.0},
        expected_version_id=v2_id,
    )
    assert stale["status"] == "STALE_VERSION"
    assert strategy.active_version_id == v1_id
    assert strategy.state == "ACTIVE"
