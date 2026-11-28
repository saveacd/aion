"""Orchestrator tests: degradation, veto and the no-execution guarantee."""

from __future__ import annotations

import asyncio
import json
import sys
import uuid
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

pytest.importorskip("pydantic", reason="pydantic is required for agent schemas")

from aion.agents.base import AgentContext, NullRunRecorder  # noqa: E402
from aion.agents.orchestrator import Orchestrator  # noqa: E402
from aion.agents.schemas import TradeIntentCandidate  # noqa: E402
from aion.agents.specialists import (  # noqa: E402
    AdversarialReviewAgent,
    ChiefDecisionAgent,
    DerivativesAgent,
    MarketRegimeAgent,
    StrategyResearchAgent,
    TechnicalAnalysisAgent,
)
from aion.gateway.base import ModelResponse, ProviderError  # noqa: E402
from aion.gateway.budget import BudgetExceeded  # noqa: E402

D = Decimal

COMMON: dict[str, Any] = {
    "summary": "analysis ok",
    "evidence": ["provided_inputs"],
    "assumptions": [],
    "confidence": 0.8,
    "warnings": [],
    "recommended_action": "hold",
}

MARKET = {**COMMON, "regime": "TRENDING_UP"}
TECHNICAL = {
    **COMMON,
    "timeframe_structure": {"15m": "UP"},
    "indicator_readings": {"rsi": 55},
    "key_levels": [100],
    "cited_inputs": ["indicators"],
}
DERIVATIVES = {
    **COMMON,
    "funding_rate": 0.0001,
    "open_interest": 1000,
    "basis_pct": 0.01,
    "data_missing": False,
    "missing_fields": [],
}
STRATEGY = {
    **COMMON,
    "strategy_hypothesis": "trend following",
    "parameter_ranges": {"ema": {"low": 10, "high": 50}},
    "invalidation_conditions": ["close below support"],
    "validation_plan": ["backtest"],
}
CHIEF_TRADE = {
    **COMMON,
    "confidence": 0.85,
    "decision": "TRADE",
    "reason": "trend setup",
    "trade_intent": {
        "symbol": "BTCUSDT",
        "side": "BUY",
        "position_side": "LONG",
        "order_type": "MARKET",
        "notional_usd": 100,
        "leverage": 3,
        "stop_loss": 95,
        "take_profit": 110,
        "time_in_force": "GTC",
        "confidence": 0.8,
        "reason": "trend",
        "evidence_refs": ["market_regime"],
    },
}
CHIEF_NO_TRADE = {**COMMON, "decision": "NO_TRADE", "reason": "signal conflict"}
ADVERSARIAL_PASS = {**COMMON, "verdict": "PASS"}
ADVERSARIAL_VETO = {**COMMON, "verdict": "VETO", "logic_gaps": ["look-ahead bias"]}


def all_payloads() -> dict[str, Any]:
    return {
        "market_regime": MARKET,
        "technical_analysis": TECHNICAL,
        "derivatives": DERIVATIVES,
        "strategy_research": STRATEGY,
        "chief_decision": CHIEF_TRADE,
        "adversarial_review": ADVERSARIAL_PASS,
    }


class StubGateway:
    """In-process gateway replacement. No HTTP, no database, no orders."""

    def __init__(
        self,
        payloads: dict[str, Any],
        *,
        fail: set[str] | None = None,
        budget_fail: set[str] | None = None,
        slow: set[str] | None = None,
    ) -> None:
        self.payloads = payloads
        self.fail = fail or set()
        self.budget_fail = budget_fail or set()
        self.slow = slow or set()
        self.calls: list[str] = []

    def run_usage(self, run_id: uuid.UUID) -> tuple[int, int]:
        return (10 * len(self.calls), 5 * len(self.calls))

    async def call(
        self,
        role: str,
        messages: list[Any],
        json_schema: dict[str, Any] | None = None,
        *,
        run_id: uuid.UUID | str | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
        purpose: str | None = None,
    ) -> ModelResponse:
        self.calls.append(role)
        if role in self.budget_fail:
            raise BudgetExceeded("daily", D("1"), D("2"))
        if role in self.fail:
            raise ProviderError("stub", "HTTP 500", retryable=True)
        if role in self.slow:
            await asyncio.sleep(30)
        return ModelResponse(
            text=json.dumps(self.payloads[role]),
            model="stub-model",
            provider="stub",
            input_tokens=10,
            output_tokens=5,
            cost_usd=D("0.001"),
            latency_ms=1,
            raw={},
        )


AGENTS = (
    MarketRegimeAgent,
    TechnicalAnalysisAgent,
    DerivativesAgent,
    StrategyResearchAgent,
    ChiefDecisionAgent,
    AdversarialReviewAgent,
)


def build(
    payloads: dict[str, Any],
    *,
    fail: set[str] | None = None,
    budget_fail: set[str] | None = None,
    slow: set[str] | None = None,
    timeout_seconds: float = 5.0,
) -> tuple[Orchestrator, StubGateway]:
    gateway = StubGateway(payloads, fail=fail, budget_fail=budget_fail, slow=slow)
    agents = [cls(gateway) for cls in AGENTS]  # type: ignore[arg-type]
    settings = SimpleNamespace(agent_max_concurrency=3, agent_run_timeout_seconds=timeout_seconds)
    orchestrator = Orchestrator(
        gateway,  # type: ignore[arg-type]
        agents,
        recorder=NullRunRecorder(),
        settings=settings,
    )
    return orchestrator, gateway


def context() -> AgentContext:
    return AgentContext(
        symbol="BTCUSDT",
        interval="15m",
        run_id=uuid.uuid4(),
        inputs={"indicators": {"rsi": 55}, "candles": []},
    )


def test_full_success_returns_candidate_without_executing() -> None:
    orchestrator, gateway = build(all_payloads())
    before = {name for name in sys.modules if name.startswith("aion.execution")}

    result = asyncio.run(orchestrator.analyze(context()))

    assert result.decision == "TRADE"
    assert result.degraded is False
    assert isinstance(result.trade_intent, TradeIntentCandidate)
    assert result.trade_intent.leverage == 3
    assert set(gateway.calls) == {
        "market_regime",
        "technical_analysis",
        "derivatives",
        "strategy_research",
        "chief_decision",
        "adversarial_review",
    }
    # The proposal is a plain schema object; no execution module was newly loaded
    # by this call. (Other tests may have imported the package already.)
    after = {name for name in sys.modules if name.startswith("aion.execution")}
    assert after == before


def test_public_research_is_reused_for_different_account_decisions() -> None:
    async def exercise() -> None:
        research_runner, research_gateway = build(all_payloads())
        research = await research_runner.research_market(context())
        assert research is not None
        assert set(research_gateway.calls) == {
            "market_regime", "technical_analysis", "derivatives", "strategy_research",
        }

        flat_runner, flat_gateway = build(all_payloads())
        flat = await flat_runner.analyze(context(), shared_research=research)
        assert flat.is_trade

        holding_runner, holding_gateway = build({
            **all_payloads(),
            "chief_decision": {**CHIEF_NO_TRADE, "position_action": "REDUCE"},
        })
        holding_ctx = context()
        holding_ctx.inputs["managed_positions"] = [{"symbol": "BTCUSDT", "side": "LONG"}]
        holding = await holding_runner.analyze(holding_ctx, shared_research=research)
        assert holding.reasons == ["REDUCE: signal conflict"]
        assert holding.trade_intent is None

        assert flat_gateway.calls == holding_gateway.calls == ["chief_decision", "adversarial_review"]

    asyncio.run(exercise())


def test_agent_failure_degrades_to_no_trade() -> None:
    orchestrator, gateway = build(all_payloads(), fail={"derivatives"})

    result = asyncio.run(orchestrator.analyze(context()))

    assert result.decision == "NO_TRADE"
    assert result.degraded is True
    assert result.trade_intent is None
    assert any(reason.startswith("agent_provider_error:derivatives") for reason in result.reasons)
    assert "strategy_research" not in gateway.calls


def test_adversarial_veto_forces_no_trade() -> None:
    payloads = all_payloads()
    payloads["adversarial_review"] = ADVERSARIAL_VETO
    orchestrator, _ = build(payloads)

    result = asyncio.run(orchestrator.analyze(context()))

    assert result.decision == "NO_TRADE"
    assert result.degraded is False
    assert result.reasons == ["adversarial_veto"]
    assert result.adversarial_verdict == "VETO"
    assert result.trade_intent is None


def test_chief_no_trade_is_respected() -> None:
    payloads = all_payloads()
    payloads["chief_decision"] = CHIEF_NO_TRADE
    orchestrator, _ = build(payloads)

    result = asyncio.run(orchestrator.analyze(context()))

    assert result.decision == "NO_TRADE"
    assert result.degraded is False
    assert result.reasons == ["signal conflict"]


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("request_group", ["orders", "snapshots", "risk"])
async def test_live_chief_reads_scoped_trading_tools(
    request_group, settings, trader_user, admin_user, db_session, monkeypatch,
) -> None:
    from aion.core.db import get_sessionmaker
    from aion.models.account import AccountSnapshot, PositionSnapshot, TradingControlState
    from aion.models.base import utcnow
    from aion.models.market import MarketSnapshot
    from aion.models.trading import Fill, Order
    from aion.services import agent_service

    now = utcnow()
    db_session.add_all([
        AccountSnapshot(user_id=trader_user.id, mode="TESTNET", captured_at=now, total_wallet_balance=100),
        AccountSnapshot(user_id=admin_user.id, mode="TESTNET", captured_at=now, total_wallet_balance=500),
        PositionSnapshot(
            user_id=trader_user.id, mode="TESTNET", captured_at=now,
            symbol="BTCUSDT", position_side="LONG", quantity=1, entry_price=100,
        ),
        MarketSnapshot(symbol="BTCUSDT", source_ts=now, last_price=101),
        TradingControlState(id=1, stop_new_trades=True),
    ])
    orders = []
    for key, user, mode, symbol in [
        ("owned", trader_user, "TESTNET", "BTCUSDT"),
        ("another-user", admin_user, "TESTNET", "BTCUSDT"),
        ("another-mode", trader_user, "MAINNET", "BTCUSDT"),
        ("another-symbol", trader_user, "TESTNET", "ETHUSDT"),
    ]:
        order = Order(
            user_id=user.id, mode=mode, symbol=symbol, client_order_id=key, side="BUY",
            order_type="LIMIT", quantity=D("0.010"), filled_quantity=D("0.004"),
            status="PARTIALLY_FILLED", error_message="private exchange response",
        )
        orders.append(order)
        db_session.add(order)
    await db_session.flush()
    for order in orders:
        db_session.add(Fill(
            order_id=order.id, exchange_trade_id=f"fill-{order.client_order_id}", symbol=order.symbol,
            side=order.side, price=100, quantity=D("0.004"), quote_quantity=D("0.4"), traded_at=now,
        ))
    await db_session.commit()

    names = {
        "orders": ["get_open_orders", "get_order_status", "get_fills"],
        "snapshots": ["get_account_state", "get_positions", "get_market_snapshot"],
        "risk": ["get_risk_state", "get_order_status", "get_fills"],
    }[request_group]
    queries = [{"name": name} for name in names]
    if request_group == "orders":
        queries[1]["order_id"] = str(orders[0].id)
    if request_group == "risk":
        queries[1]["order_id"] = str(orders[1].id)
        queries[2]["order_id"] = str(orders[2].id)
    orchestrator, gateway = build({
        **all_payloads(),
        "chief_decision": {**CHIEF_NO_TRADE, "trading_queries": queries},
        "adversarial_review": ADVERSARIAL_VETO,
    })
    original_call = gateway.call

    async def call(role, messages, *args, **kwargs):
        tools = json.loads(messages[1].content)["provided_inputs"]["trading_tools"]
        if tools["queries_available"]:
            assert role == "chief_decision" and "results" not in tools
        else:
            assert [result["name"] for result in tools["results"]] == names
            results = tools["results"]
            if request_group == "orders":
                assert results[0]["data"]["total"] == results[2]["data"]["total"] == 1
                order = results[1]["data"]
                assert order["status"] == "PARTIALLY_FILLED"
                assert D(order["remaining_quantity"]) == D("0.006")
                assert "private exchange response" not in messages[1].content
            elif request_group == "snapshots":
                assert D(results[0]["data"]["total_wallet_balance"]) == 100
                assert len(results[1]["data"]["positions"]) == 1 and not results[1]["data"]["stale"]
                assert D(results[2]["data"]["last_price"]) == 101
            else:
                assert "STOP_NEW_TRADES" in results[0]["data"]["reason_codes"]
                assert results[1]["reason_code"] == "NOT_FOUND"
                assert results[2]["data"]["items"] == []
            gateway.payloads["chief_decision"] = CHIEF_TRADE
        return await original_call(role, messages, *args, **kwargs)

    async def inputs(*args, **kwargs):
        return context().inputs

    monkeypatch.setattr(gateway, "call", call)
    monkeypatch.setattr(agent_service, "build_inputs", inputs)
    monkeypatch.setattr(agent_service, "build_orchestrator", lambda *_: orchestrator)
    result = await agent_service.run_analysis(
        settings=settings, session_factory=get_sessionmaker(), user_id=trader_user.id,
        symbol="BTCUSDT", interval="15m", run_id=uuid.uuid4(), timeout_seconds=2, mode="TESTNET",
        market_research={"version": "test", "as_of": now, "inputs": {"interval": "15m"}, "conclusions": {}},
    )
    assert result is not None and result.reasons == ["adversarial_veto"]
    assert gateway.calls == ["chief_decision", "chief_decision", "adversarial_review"]


def test_chief_cannot_repeat_a_trading_query_round() -> None:
    requests = [{"name": "get_risk_state"}]
    orchestrator, gateway = build({
        **all_payloads(), "chief_decision": {**CHIEF_NO_TRADE, "trading_queries": requests},
    })
    calls = []

    async def read_tools(queries):
        calls.append(queries)
        return []

    result = asyncio.run(orchestrator.analyze(context(), shared_research={}, read_trading_tools=read_tools))
    assert result.degraded and not result.is_trade
    assert result.reasons == ["trading_query_round_exhausted"]
    assert gateway.calls == ["chief_decision", "chief_decision"] and len(calls) == 1


def test_low_confidence_downgrades_to_no_trade() -> None:
    payloads = all_payloads()
    chief = json.loads(json.dumps(CHIEF_TRADE))
    chief["trade_intent"]["confidence"] = 0.4
    payloads["chief_decision"] = chief
    orchestrator, _ = build(payloads)

    result = asyncio.run(orchestrator.analyze(context()))

    assert result.decision == "NO_TRADE"
    assert result.reasons == ["low_confidence"]
    assert result.trade_intent is None


def test_budget_exceeded_degrades_to_no_trade() -> None:
    orchestrator, _ = build(all_payloads(), budget_fail={"market_regime"})

    result = asyncio.run(orchestrator.analyze(context()))

    assert result.decision == "NO_TRADE"
    assert result.degraded is True
    assert "budget_exceeded" in result.reasons


def test_agent_timeout_degrades_to_no_trade() -> None:
    orchestrator, _ = build(all_payloads(), slow={"technical_analysis"}, timeout_seconds=0.05)

    result = asyncio.run(orchestrator.analyze(context()))

    assert result.decision == "NO_TRADE"
    assert result.degraded is True
    assert "agent_timeout:technical_analysis" in result.reasons
