"""Tests for PHASE 05 (v2.18) Multi-Agent Research Network, Dynamic Model Router,
Research Lineage Graph, and Attribution-to-Research Closed Loop.
"""

from __future__ import annotations

import datetime as dt
import math
from decimal import Decimal as D

import pytest

from aion.agents.research_network import (
    SIX_RESEARCH_LABS,
    Permission,
    check_agent_permission,
    validate_lab_sandbox_expression,
)
from aion.core.db import get_sessionmaker
from aion.gateway.router import DynamicModelRouter
from aion.models.autopilot import TradeOutcome
from aion.models.market import MarketCandle

START = dt.datetime(2026, 3, 1, tzinfo=dt.UTC)
STEP = dt.timedelta(minutes=15)


def test_three_department_permissions_and_six_lab_sandboxes() -> None:
    assert len(SIX_RESEARCH_LABS) == 6

    # Research specialists can submit blind hypotheses, NEVER touch trading gateway or secrets.
    assert check_agent_permission("microstructure_orderflow_researcher", Permission.SUBMIT_BLIND_HYPOTHESIS) is True
    assert check_agent_permission("microstructure_orderflow_researcher", Permission.PROPOSE_SCOPED_ORDER_INTENT) is False
    assert check_agent_permission("microstructure_orderflow_researcher", "read_exchange_api_secret") is False
    assert check_agent_permission("chief_decision", "bypass_risk_engine") is False
    assert check_agent_permission("statistical_validator", "modify_referee_statistical_thresholds") is False

    # Validation auditors can veto and run independent validation, never propose orders.
    assert check_agent_permission("statistical_validator", Permission.RUN_INDEPENDENT_VALIDATION) is True
    assert check_agent_permission("statistical_validator", Permission.PROPOSE_SCOPED_ORDER_INTENT) is False

    # Microstructure lab can use ORDERBOOK_IMBALANCE(8), but NOT LONG_SHORT_CROWDING(64)!
    ok_expr, err = validate_lab_sandbox_expression(
        "microstructure_orderflow_lab",
        ["gate", ["tanh", ["ORDERBOOK_IMBALANCE", 8]], ["tanh", ["TAKER_FLOW_IMBALANCE", 8]]],
    )
    assert ok_expr is True and err is None

    bad_expr, violation = validate_lab_sandbox_expression(
        "microstructure_orderflow_lab",
        ["LONG_SHORT_CROWDING", 64],
    )
    assert bad_expr is False
    assert violation is not None and "DISALLOWED_LEAF" in violation


@pytest.mark.asyncio(loop_scope="session")
async def test_dynamic_model_router_contribution_adversarial_and_budget_routing() -> None:
    router = DynamicModelRouter()

    # Adversarial review prefers a distinct provider from primary decision when >=2 providers exist.
    adv_route = await router.resolve_route(
        "adversarial_review",
        available_providers=("anthropic", "openai"),
        primary_decision_provider="anthropic",
    )
    assert adv_route.provider == "openai"

    # High-contribution factor researcher gets promoted to high_reasoning tier.
    router.record_outcome(
        "microstructure_orderflow_researcher",
        submitted=6,
        validated=5,
        marginal_sharpe=1.8,
        cost_usd=0.05,
    )
    promoted = await router.resolve_route(
        "microstructure_orderflow_researcher",
        available_providers=("anthropic",),
    )
    assert promoted.model == "claude-opus-4-1"

    # Persistently failing researcher (>=5 submissions, 0 validated) gets throttled to economical tier.
    router.record_outcome("alt_data_researcher", submitted=6, validated=0, cost_usd=0.40, failed=True)
    throttled = await router.resolve_route("alt_data_researcher", available_providers=("anthropic",))
    assert throttled.model == "claude-3-5-haiku-latest"

    # Tight remaining budget forces economical model across the board.
    tight = await router.resolve_route(
        "chief_decision",
        available_providers=("anthropic",),
        remaining_budget_usd=D("0.05"),
    )
    assert tight.model == "claude-3-5-haiku-latest"

    board = router.leaderboard()
    assert board[0]["role"] == "microstructure_orderflow_researcher"
    assert board[0]["contribution_score"] > board[-1]["contribution_score"]


@pytest.mark.asyncio(loop_scope="session")
async def test_blind_arena_lineage_graph_and_attribution_spawns_research(client, auth_headers, admin_user) -> None:
    factory = get_sessionmaker()
    now = dt.datetime.now(dt.UTC)
    base_start = now - dt.timedelta(minutes=15 * 420)

    async with factory() as db:
        candles = [
            MarketCandle(
                symbol="BTCUSDT",
                interval="15m",
                open_time=base_start + i * STEP,
                close_time=base_start + (i + 1) * STEP - dt.timedelta(milliseconds=1),
                open=D(f"{50000 + 200 * math.sin(i / 9.0) + i * 2:.2f}"),
                high=D(f"{50080 + 200 * math.sin(i / 9.0) + i * 2:.2f}"),
                low=D(f"{49920 + 200 * math.sin(i / 9.0) + i * 2:.2f}"),
                close=D(f"{50020 + 200 * math.sin(i / 9.0) + i * 2:.2f}"),
                volume=D("300") + D(str(i % 40)),
                quote_volume=D("15000000"),
                is_final=True,
                source="binance",
            )
            for i in range(410)
        ]
        db.add_all(candles)

        # Insert 4 losing TradeOutcomes in RANGING regime to trigger attribution decay!
        for k in range(4):
            db.add(
                TradeOutcome(
                    mode="PAPER",
                    user_id=admin_user.id,
                    symbol="BTCUSDT",
                    position_side="LONG",
                    quantity=D("0.1"),
                    entry_price=D("50000"),
                    exit_price=D("49500"),
                    pnl_usd=D("-50"),
                    r_multiple=D("-1.0"),
                    exit_reason="SL",
                    regime="RANGING",
                    confidence=D("0.7"),
                    holding_minutes=45,
                    opened_at=now - dt.timedelta(hours=10 - k),
                    closed_at=now - dt.timedelta(hours=9 - k),
                )
            )
        await db.commit()

    topo = await client.get("/api/v1/agents/research-network", headers=auth_headers)
    assert topo.status_code == 200, topo.text
    assert len(topo.json()["laboratories"]) == 6
    assert len(topo.json()["departments"]["research"]) == 8
    assert len(topo.json()["departments"]["validation"]) == 6

    arena_resp = await client.post(
        "/api/v1/agents/research-network/arena",
        headers=auth_headers,
        json={"symbol": "BTCUSDT", "interval": "15m", "horizon_bars": 4},
    )
    assert arena_resp.status_code == 200, arena_resp.text
    arena_body = arena_resp.json()
    assert arena_body["status"] == "COMPLETED"
    assert arena_body["execution_enabled"] is False
    assert arena_body["lineage_recorded"]["nodes_recorded"] >= 2

    attr_resp = await client.post("/api/v1/learning/attribution?symbol=BTCUSDT", headers=auth_headers)
    assert attr_resp.status_code == 200, attr_resp.text
    attr_body = attr_resp.json()
    assert len(attr_body["spawned_task_ids"]) == 1
    assert attr_body["buckets"][0]["decay_detected"] is True

    # Calling attribution a second time on the same day is idempotent (no duplicate queued task!).
    attr_resp_2 = await client.post("/api/v1/learning/attribution?symbol=BTCUSDT", headers=auth_headers)
    assert attr_resp_2.status_code == 200
    assert attr_resp_2.json()["spawned_task_ids"] == []

    lineage_resp = await client.get("/api/v1/agents/lineage?symbol=BTCUSDT", headers=auth_headers)
    assert lineage_resp.status_code == 200, lineage_resp.text
    l_body = lineage_resp.json()
    assert l_body["node_count"] >= 4
    assert l_body["edge_count"] >= 2
    assert "ATTRIBUTION" in l_body["counts_by_type"]
    assert "HYPOTHESIS" in l_body["counts_by_type"]
