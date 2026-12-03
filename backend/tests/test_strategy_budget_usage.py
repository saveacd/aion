"""PostgreSQL integration checks for order-backed allocations."""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from decimal import Decimal as D

import pytest
from test_execution_engine import RULES, FakeBroker, make_intent

from aion.core.db import get_sessionmaker
from aion.execution.engine import ExecutionEngine
from aion.models.autopilot import LivePosition
from aion.models.base import utcnow
from aion.models.trading import Order, OrderEvent, RiskDecision
from aion.services.strategy_budgets import strategy_budget_usage

pytestmark = pytest.mark.asyncio(loop_scope="session")


async def _reserve(client, headers, strategy_id, *, mode="TESTNET", ceiling=170):
    response = await client.post("/api/v1/system/venues/allocate-budgets", headers=headers, json={
        "mode": mode,
        "account_max_exposure_usd": ceiling,
        "account_daily_loss_limit_usd": 20,
        "requests": [{"strategy_id": str(strategy_id), "requested_exposure_usd": ceiling}],
    })
    assert response.status_code == 200, response.text
    return response.json()


async def _approved(db, user_id, strategy_id, *, mode="TESTNET"):
    intent = make_intent(
        id=uuid.uuid4(), intent_key=uuid.uuid4().hex, user_id=user_id, strategy_id=strategy_id,
        mode=mode, status="APPROVED", entry_price=D("10000"), quantity=D("0.01"),
        expires_at=utcnow() + dt.timedelta(minutes=5),
    )
    decision = RiskDecision(id=uuid.uuid4(), intent_id=intent.id, user_id=user_id,
                            symbol=intent.symbol, approved=True, mode=mode)
    db.add(intent)
    await db.flush()
    db.add(decision)
    await db.flush()
    return intent, decision


async def test_parallel_submissions_hold_only_one_slot_and_cancel_releases_it(client, auth_headers, admin_user, db_session):
    strategy_id = uuid.uuid4()
    user_id = admin_user.id
    await _reserve(client, auth_headers, strategy_id)
    intents = [await _approved(db_session, user_id, strategy_id) for _ in range(3)]
    await db_session.commit()

    broker = FakeBroker()
    engine = ExecutionEngine(broker, get_sessionmaker())
    first, second = await asyncio.gather(*(engine.submit(intent, decision, RULES) for intent, decision in intents[:2]))
    assert sorted(order.status for order in (first, second)) == ["ACKNOWLEDGED", "REJECTED"]
    rejected = next(order for order in (first, second) if order.status == "REJECTED")
    assert rejected.error_code == "STRATEGY_BUDGET_EXPOSURE_EXCEEDED"
    sent = next(order for order in (first, second) if order.status == "ACKNOWLEDGED")
    assert broker.new_order_calls == 1
    sent_request = next(item for item in intents if item[0].id == sent.intent_id)
    restarted = ExecutionEngine(broker, get_sessionmaker())
    assert (await restarted.submit(*sent_request, RULES)).id == sent.id
    assert broker.new_order_calls == 1

    async with get_sessionmaker()() as db:
        live_order = await db.get(Order, sent.id, with_for_update=True)
        await restarted.cancel_in_session(db, live_order)
        await db.commit()
    assert (await restarted.submit(*intents[2], RULES)).status == "ACKNOWLEDGED"
    assert broker.new_order_calls == 2


async def test_unknown_fill_and_pending_amendment_are_counted_until_resolved(client, auth_headers, admin_user, db_session):
    strategy_id = uuid.uuid4()
    user_id = admin_user.id
    intent, decision = await _approved(db_session, user_id, strategy_id)
    order = Order(
        id=uuid.uuid4(), intent_id=intent.id, risk_decision_id=decision.id, user_id=user_id,
        client_order_id="budget-amend", symbol="BTCUSDT", side="BUY", position_side="LONG",
        purpose="ENTRY", mode="TESTNET", order_type="LIMIT", status="UNKNOWN",
        price=D("10000"), quantity=D("0.01"), filled_quantity=D("0.003"), avg_fill_price=D("10000"),
    )
    db_session.add(order)
    await db_session.flush()
    amendment = uuid.uuid4().hex
    db_session.add(OrderEvent(
        order_id=order.id, event_type="AMEND_REQUEST",
        payload={"request_id": amendment, "quantity": "0.016", "price": "10000"},
    ))
    await db_session.commit()

    args = dict(user_id=user_id, mode="TESTNET", strategy_id=strategy_id, symbol="BTCUSDT")
    assert (await strategy_budget_usage(db_session, **args)).exposure == 160
    plan = await _reserve(client, auth_headers, strategy_id, ceiling=200)
    item = plan["allocations"][str(strategy_id)]
    assert D(item["current_exposure_usd"]) == 160
    assert D(item["exposure_limit_usd"]) == 200
    assert (await strategy_budget_usage(db_session, **{**args, "mode": "PAPER"})).exposure == 0

    order.status = "CANCELED"
    await db_session.commit()
    assert (await strategy_budget_usage(db_session, **args)).exposure == 30
    position = LivePosition(
        intent_id=intent.id, entry_order_id=order.id, user_id=user_id, mode="TESTNET",
        symbol="BTCUSDT", position_side="LONG", quantity=D("0.003"), entry_price=D("10000"), status="OPEN",
    )
    db_session.add(position)
    await db_session.commit()
    assert (await strategy_budget_usage(db_session, **args)).exposure == 30
    order.status = "FILLED"
    order.filled_quantity = D("0.006")
    await db_session.commit()
    assert (await strategy_budget_usage(db_session, **args)).exposure == 60
    exit_order = Order(
        id=uuid.uuid4(), client_order_id="budget-exit", intent_id=intent.id, user_id=user_id,
        mode="TESTNET", symbol="BTCUSDT", purpose="EXIT", side="SELL", order_type="MARKET",
        quantity=D("0.002"), status="FILLED",
    )
    db_session.add(exit_order)
    await db_session.flush()
    db_session.add(OrderEvent(
        order_id=exit_order.id, event_type="EXIT_FILL_ACCOUNTED",
        payload={"position_id": str(position.id), "quantity": "0.002", "partial_realized_pnl": "-21"},
    ))
    position.quantity = D("0.004")
    await db_session.commit()
    usage = await strategy_budget_usage(db_session, **args)
    assert usage.exposure == 40
    assert usage.realized_pnl == -21
    from aion.services.strategy_budgets import entry_budget_rejection
    assert await entry_budget_rejection(db_session, intent, D(10)) == "STRATEGY_BUDGET_DAILY_LOSS_EXCEEDED"
    position.status = "CLOSED"
    await db_session.commit()
    assert (await strategy_budget_usage(db_session, **args)).exposure == 0


async def test_paper_uses_its_own_plan_and_reports_occupancy(client, auth_headers, admin_user, db_session, monkeypatch):
    from unittest.mock import AsyncMock

    from aion.execution.paper import PaperBroker
    from aion.models.autopilot import PaperPosition

    strategy_id = uuid.uuid4()
    user_id = admin_user.id
    await _reserve(client, auth_headers, strategy_id, mode="PAPER", ceiling=150)
    intents = [await _approved(db_session, user_id, strategy_id, mode="PAPER") for _ in range(3)]
    await db_session.commit()
    broker = PaperBroker(get_sessionmaker(), slippage_bps=D(0))
    monkeypatch.setattr(broker, "latest_price", AsyncMock(return_value=D(10000)))

    order = await broker.submit_entry(db_session, *intents[0])
    await db_session.commit()
    assert order.status == "FILLED"
    assert (await broker.submit_entry(db_session, *intents[0])).id == order.id
    assert await broker.submit_entry(db_session, *intents[1]) is None
    assert intents[1][0].rejection_code == "STRATEGY_BUDGET_EXPOSURE_EXCEEDED"
    await db_session.commit()

    route = "/api/v1/system/venues/strategy-budgets"
    paper = (await client.get(route + "?mode=PAPER", headers=auth_headers)).json()
    assert D(paper["items"][0]["occupied_exposure_usd"]) == 100
    other = (await client.get(route + "?mode=TESTNET", headers=auth_headers)).json()
    assert other["items"] == []

    from sqlalchemy import select
    position = await db_session.scalar(select(PaperPosition).where(PaperPosition.entry_order_id == order.id))
    await broker.close_position(db_session, position, exit_price=D(10000), reason="MANUAL")
    await db_session.commit()
    assert (await broker.submit_entry(db_session, *intents[2])).status == "FILLED"


async def test_live_plan_prevents_two_strategies_claiming_same_netted_symbol(client, auth_headers, admin_user, db_session):
    left, right = uuid.uuid4(), uuid.uuid4()
    response = await client.post("/api/v1/system/venues/allocate-budgets", headers=auth_headers, json={
        "mode": "TESTNET", "account_max_exposure_usd": 400,
        "requests": [{"strategy_id": str(x), "requested_exposure_usd": 150} for x in (left, right)],
    })
    assert response.status_code == 200, response.text
    user_id = admin_user.id
    first = await _approved(db_session, user_id, left)
    second = await _approved(db_session, user_id, right)
    await db_session.commit()
    engine = ExecutionEngine(FakeBroker(), get_sessionmaker())
    assert (await engine.submit(*first, RULES)).status == "ACKNOWLEDGED"
    rejected = await engine.submit(*second, RULES)
    assert rejected.error_code == "STRATEGY_BUDGET_NETTED_SYMBOL_IN_USE"


@pytest.mark.parametrize("mode", ["PAPER", "TESTNET", "MAINNET"])
@pytest.mark.parametrize("change,expected", [
    ("rollover", "STRATEGY_VERSION_CHANGED"),
    ("suspend", "STRATEGY_UNAVAILABLE"),
    ("unchanged", None),
])
async def test_agent_entry_uses_strategy_observed_at_decision(db_session, admin_user, mode, change, expected):
    from sqlalchemy import select

    from aion.execution.paper import PaperBroker
    from aion.models import MarketSnapshot
    from aion.models.trading import Strategy, StrategyVersion

    strategy = Strategy(name="entry recheck", user_id=admin_user.id, state="ACTIVE", symbols=["BTCUSDT"])
    db_session.add(strategy)
    await db_session.flush()
    first, second = [StrategyVersion(strategy_id=strategy.id, version=n, is_approved=True) for n in (1, 2)]
    db_session.add_all([first, second])
    await db_session.flush()
    strategy.active_version_id = first.id
    intent, decision = await _approved(db_session, admin_user.id, strategy.id, mode=mode)
    intent.intent_key = f"auto-{intent.id}"
    intent.strategy_version_id = first.id
    db_session.add(MarketSnapshot(symbol="BTCUSDT", last_price=D(10000), mark_price=D(10000)))
    await db_session.commit()

    if change == "rollover":
        strategy.active_version_id = second.id
    if change == "suspend":
        strategy.state = "SUSPENDED"
    await db_session.commit()

    if mode == "PAPER":
        broker = PaperBroker(get_sessionmaker())
        order = await broker.submit_entry(db_session, intent, decision)
        await db_session.commit()
        if expected:
            assert order is None and intent.rejection_code == expected
        else:
            assert order.status == "FILLED"
    else:
        exchange = FakeBroker()
        order = await ExecutionEngine(exchange, get_sessionmaker()).submit(intent, decision, RULES)
        if expected:
            assert order.status == "REJECTED" and order.error_code == expected
            assert exchange.new_order_calls == 0
        else:
            assert order.status == "ACKNOWLEDGED" and exchange.new_order_calls == 1
    if expected:
        assert not await db_session.scalar(select(Order.id).where(Order.intent_id == intent.id, Order.status == "FILLED"))
