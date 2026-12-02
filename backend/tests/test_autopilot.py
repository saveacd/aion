"""Autopilot + paper broker + learning loop tests (all PAPER, no network)."""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from decimal import Decimal

import pytest
from sqlalchemy import select

from aion.core.db import get_sessionmaker
from aion.execution.paper import PaperBroker
from aion.models import (
    AutopilotConfig,
    LearningLesson,
    MarketSnapshot,
    PaperPosition,
    TradeIntent,
    TradeOutcome,
    TradingControlState,
)
from aion.models.account import AccountSnapshot
from aion.models.base import utcnow
from aion.models.trading import Fill, Order, OrderEvent, RiskDecision
from aion.services.autopilot import _consume_watch_triggers, run_user_cycle
from aion.services.learning import close_due_positions_and_record, performance_report

pytestmark = pytest.mark.asyncio(loop_scope="session")

D = Decimal


async def _seed_price(symbol: str, price: str) -> None:
    async with get_sessionmaker()() as db:
        db.add(MarketSnapshot(symbol=symbol, last_price=D(price), mark_price=D(price)))
        await db.commit()


async def _make_intent(user_id, *, notional: str = "1000", stop: str = "49000", tp: str = "52000", direction: str = "LONG"):
    async with get_sessionmaker()() as db:
        intent = TradeIntent(
            intent_key=f"test-{utcnow().timestamp()}-{user_id}",
            symbol="BTCUSDT",
            side="BUY" if direction == "LONG" else "SELL",
            position_side=direction,
            notional_usd=D(notional),
            requested_leverage=5,
            stop_loss=D(stop) if stop else None,
            take_profit=D(tp) if tp else None,
            confidence=D("0.8"),
            status="APPROVED",
            expires_at=utcnow() + dt.timedelta(minutes=5),
            mode="PAPER",
            user_id=user_id,
        )
        db.add(intent)
        await db.flush()
        decision = RiskDecision(
            intent_id=intent.id, symbol="BTCUSDT", approved=True, mode="PAPER",
            user_id=user_id,
        )
        db.add(decision)
        await db.commit()
        await db.refresh(intent)
        await db.refresh(decision)
        db.expunge(intent)
        db.expunge(decision)
        return intent, decision


async def test_paper_broker_entry_fill_math(trader_user):
    await _seed_price("BTCUSDT", "50000")
    intent, decision = await _make_intent(trader_user.id)
    broker = PaperBroker(get_sessionmaker())

    async with get_sessionmaker()() as db:
        order = await broker.submit_entry(db, intent, decision)
        assert order is not None
        await db.commit()

    async with get_sessionmaker()() as db:
        order = await db.scalar(select(Order).where(Order.intent_id == intent.id))
        assert order is not None and order.status == "FILLED" and order.mode == "PAPER"
        # BUY slips up by 2 bps.
        assert D(order.avg_fill_price) == D("50000") * D("1.0002")
        fill = await db.scalar(select(Fill).where(Fill.order_id == order.id))
        assert fill is not None
        assert D(fill.quote_quantity) == pytest.approx(D("1000"), rel=D("0.0001"))
        assert D(fill.commission) == pytest.approx(D("0.4"), rel=D("0.0001"))
        position = await db.scalar(
            select(PaperPosition).where(PaperPosition.intent_id == intent.id)
        )
        assert position is not None and position.status == "OPEN"
        assert position.leverage == 5
        snapshot = await db.scalar(
            select(AccountSnapshot)
            .where(AccountSnapshot.user_id == trader_user.id, AccountSnapshot.mode == "PAPER")
            .order_by(AccountSnapshot.captured_at.desc())
        )
        assert snapshot is not None
        # Entry fee is charged to equity immediately.
        assert D(snapshot.total_wallet_balance) == pytest.approx(
            D("10000") - D("0.4"), rel=D("0.0001")
        )


async def test_paper_broker_close_take_profit(trader_user):
    await _seed_price("BTCUSDT", "50000")
    intent, decision = await _make_intent(trader_user.id)
    broker = PaperBroker(get_sessionmaker())
    async with get_sessionmaker()() as db:
        assert await broker.submit_entry(db, intent, decision) is not None
        await db.commit()

    async with get_sessionmaker()() as db:
        position = (
            await db.execute(select(PaperPosition).where(PaperPosition.intent_id == intent.id))
        ).scalar_one()
        outcome = await broker.close_position(
            db, position, exit_price=D("52000"), reason="TP"
        )
        await db.commit()

    async with get_sessionmaker()() as db:
        position = (
            await db.execute(select(PaperPosition).where(PaperPosition.intent_id == intent.id))
        ).scalar_one()
        assert position.status == "CLOSED" and position.exit_reason == "TP"
        outcome = (
            await db.execute(select(TradeOutcome).where(TradeOutcome.intent_id == intent.id))
        ).scalar_one()
        entry = D("50000") * D("1.0002")
        exit_price = D("52000") * D("0.9998")  # SELL slips down
        qty = D("1000") / entry
        expected_gross = (exit_price - entry) * qty
        expected_fee = (exit_price + entry) * qty * D("0.0004")
        assert D(outcome.fee_usd) == pytest.approx(expected_fee, abs=D("1e-9"))
        assert D(outcome.pnl_usd) == pytest.approx(expected_gross - expected_fee, rel=D("0.001"))
        assert outcome.exit_reason == "TP"
        assert outcome.r_multiple is not None and D(outcome.r_multiple) > 0


@pytest.mark.parametrize(("direction", "stop", "gap", "slip"), [
    ("LONG", "49500", "49000", "0.9998"), ("SHORT", "50500", "51000", "1.0002"),
])
async def test_close_due_positions_stop_loss(trader_user, direction, stop, gap, slip):
    await _seed_price("BTCUSDT", "50000")
    intent, decision = await _make_intent(trader_user.id, stop=stop, tp=None, direction=direction)
    broker = PaperBroker(get_sessionmaker())
    async with get_sessionmaker()() as db:
        assert await broker.submit_entry(db, intent, decision) is not None
        await db.commit()

    # Price drops through the stop.
    await _seed_price("BTCUSDT", gap)
    closed = await close_due_positions_and_record(get_sessionmaker(), None)  # type: ignore[arg-type]
    assert closed == 1
    async with get_sessionmaker()() as db:
        position = (await db.execute(select(PaperPosition))).scalar_one()
        assert position.status == "CLOSED" and position.exit_reason == "SL"
        outcome = (await db.execute(select(TradeOutcome))).scalar_one()
        assert D(outcome.exit_price) == D(gap) * D(slip)
        assert D(outcome.pnl_usd) < 0
        snapshot = await db.scalar(select(AccountSnapshot).order_by(AccountSnapshot.captured_at.desc()).limit(1))
        assert snapshot.daily_realized_pnl == pytest.approx(outcome.pnl_usd, abs=D("1e-7"))


async def test_close_due_positions_timeout(trader_user):
    await _seed_price("BTCUSDT", "50000")
    intent, decision = await _make_intent(trader_user.id, stop=None, tp=None)
    broker = PaperBroker(get_sessionmaker())
    async with get_sessionmaker()() as db:
        assert await broker.submit_entry(db, intent, decision) is not None
        position = (await db.execute(select(PaperPosition))).scalar_one()
        position.opened_at = utcnow() - dt.timedelta(hours=49)
        await db.commit()
    closed = await close_due_positions_and_record(get_sessionmaker(), None)  # type: ignore[arg-type]
    assert closed == 1
    async with get_sessionmaker()() as db:
        position = (await db.execute(select(PaperPosition))).scalar_one()
        assert position.exit_reason == "TIMEOUT"


async def test_autopilot_blocked_by_emergency_stop(settings, trader_user):
    async with get_sessionmaker()() as db:
        db.add(TradingControlState(id=1, emergency_stop=True))
        db.add(
            AutopilotConfig(
                user_id=trader_user.id, enabled=True, auto_execute=True,
                symbols=["BTCUSDT"],
            )
        )
        await db.commit()
    await run_user_cycle(get_sessionmaker(), settings, trader_user.id)
    async with get_sessionmaker()() as db:
        cfg = await db.get(AutopilotConfig, trader_user.id)
        assert cfg.last_error is not None and "EMERGENCY_STOP" in cfg.last_error


async def test_autopilot_requires_explicit_migrated_live_authorization(settings, trader_user):
    async with get_sessionmaker()() as db:
        db.add(AutopilotConfig(
            user_id=trader_user.id, enabled=True, auto_execute=True,
            execution_mode="TESTNET", symbols=["BTCUSDT"],
        ))
        await db.commit()

    await run_user_cycle(get_sessionmaker(), settings, trader_user.id)

    async with get_sessionmaker()() as db:
        cfg = await db.get(AutopilotConfig, trader_user.id)
        assert cfg.last_error is not None
        assert "持续实盘授权" in cfg.last_error


async def test_autopilot_requires_provider(settings, trader_user, monkeypatch):
    # The deployment-level env fallback must not mask a missing provider here.
    monkeypatch.setattr(settings, "anthropic_api_key", None)
    monkeypatch.setattr(settings, "openai_api_key", None)
    async with get_sessionmaker()() as db:
        db.add(AutopilotConfig(user_id=trader_user.id, enabled=True, symbols=["BTCUSDT"]))
        await db.commit()
    await run_user_cycle(get_sessionmaker(), settings, trader_user.id)
    async with get_sessionmaker()() as db:
        cfg = await db.get(AutopilotConfig, trader_user.id)
        assert cfg.last_error is not None and "大模型" in cfg.last_error


async def test_autopilot_api_confirm_gate(client, trader_user, login):
    headers = await login("trader", "Aion-Trader-Passw0rd!")
    response = await client.get("/api/v1/autopilot", headers=headers)
    assert response.status_code == 200
    body = response.json()
    assert body["enabled"] is False and body["auto_execute"] is False

    # Enabling auto_execute without the explicit confirmation is rejected.
    response = await client.put(
        "/api/v1/autopilot", headers=headers, json={"enabled": True, "auto_execute": True}
    )
    assert response.status_code == 422

    response = await client.put(
        "/api/v1/autopilot",
        headers=headers,
        json={
            "enabled": True,
            "auto_execute": True,
            "confirm_auto_execute": True,
            "symbols": ["btcusdt"],
            "cycle_seconds": 120,
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["enabled"] is True and body["auto_execute"] is True
    assert body["symbols"] == ["BTCUSDT"]

    # Disabling the pilot also disarms auto execution.
    response = await client.put("/api/v1/autopilot", headers=headers, json={"enabled": False})
    assert response.json()["auto_execute"] is False


async def test_live_authorization_persists_and_can_be_revoked(client, trader_user, login, monkeypatch, settings):
    class FakeClient:
        async def aclose(self):
            pass

    async def resolve(*args, **kwargs):
        assert not kwargs["allow_operator_fallback"]
        return FakeClient()

    monkeypatch.setattr("aion.api.v1.autopilot.resolve_live_client", resolve)
    monkeypatch.setattr(settings, "mainnet_enabled", True)
    monkeypatch.setattr(settings, "require_totp_for_mainnet", True)
    headers = await login("trader", "Aion-Trader-Passw0rd!")
    url = "/api/v1/autopilot"
    enable = {"enabled": True, "auto_execute": True, "confirm_auto_execute": True,
              "execution_mode": "TESTNET", "max_trades_per_day": 0}
    response = await client.put(url, headers=headers, json=enable)
    assert response.status_code == 200, response.text
    authorized_at = response.json()["live_authorized_at"]
    assert authorized_at and response.json()["max_trades_per_day"] == 0

    response = await client.put(url, headers=headers, json={"cycle_seconds": 300})
    assert response.json()["live_authorized_at"] == authorized_at
    mainnet_request = {**enable, "execution_mode": "MAINNET"}
    response = await client.put(url, headers=headers, json=mainnet_request)
    assert response.status_code == 409

    import pyotp

    from aion.core.crypto import SecretBox
    from aion.models.auth import User

    secret = pyotp.random_base32()
    async with get_sessionmaker()() as db:
        user = await db.get(User, trader_user.id)
        user.totp_enabled = True
        user.totp_secret_enc = SecretBox(settings).encrypt(secret)
        await db.commit()
    response = await client.put(
        url, headers=headers, json={**mainnet_request, "totp_code": pyotp.TOTP(secret).now()}
    )
    assert response.status_code == 200, response.text
    mainnet_authorized_at = response.json()["live_authorized_at"]
    assert mainnet_authorized_at and mainnet_authorized_at != authorized_at
    response = await client.put(url, headers=headers, json={"cycle_seconds": 420})
    assert response.json()["live_authorized_at"] == mainnet_authorized_at

    response = await client.put(url, headers=headers, json={"enabled": False})
    assert response.json()["live_authorized_at"] is None
    assert response.json()["auto_execute"] is False


async def test_learning_performance_and_lessons(client, trader_user, login):
    async with get_sessionmaker()() as db:
        now = utcnow()
        for idx, pnl in enumerate((D("50"), D("-20"), D("30"))):
            db.add(
                TradeOutcome(
                    user_id=trader_user.id,
                    symbol="BTCUSDT",
                    position_side="LONG",
                    quantity=D("0.1"),
                    entry_price=D("50000"),
                    exit_price=D("51000"),
                    pnl_usd=pnl,
                    fee_usd=D("0.8"),
                    r_multiple=D("1") if pnl > 0 else D("-1"),
                    exit_reason="TP" if pnl > 0 else "SL",
                    opened_at=now - dt.timedelta(hours=2 + idx),
                    closed_at=now - dt.timedelta(hours=1 + idx),
                )
            )
        db.add(
            LearningLesson(
                user_id=trader_user.id, lesson="震荡市降低仓位", category="risk_control",
                active=True,
            )
        )
        await db.commit()

    headers = await login("trader", "Aion-Trader-Passw0rd!")
    response = await client.get("/api/v1/learning/performance", headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["total_trades"] == 3
    assert body["wins"] == 2
    assert body["win_rate"] == pytest.approx(2 / 3, rel=1e-3)
    assert D(body["total_pnl_usd"]) == D("60")
    assert len(body["equity_curve"]) == 3

    response = await client.get("/api/v1/learning/lessons", headers=headers)
    lessons = response.json()["items"]
    assert len(lessons) == 1 and lessons[0]["active"] is True

    response = await client.post(
        f"/api/v1/learning/lessons/{lessons[0]['id']}/toggle", headers=headers
    )
    assert response.status_code == 200
    assert response.json()["active"] is False


async def test_performance_report_empty(trader_user):
    async with get_sessionmaker()() as db:
        report = await performance_report(db, trader_user.id)
    assert report["total_trades"] == 0
    assert report["win_rate"] is None
    assert report["equity_curve"] == []


async def _seed_watch_plan(user_id, *, expires_in_minutes: int = 60) -> None:
    async with get_sessionmaker()() as db:
        db.add(
            AutopilotConfig(
                user_id=user_id,
                enabled=True,
                symbols=["BTCUSDT"],
                watch_plans=[
                    {
                        "symbol": "BTCUSDT",
                        "side": "BUY",
                        "entry_low": "49900",
                        "entry_high": "50100",
                        "stop_loss": "49500",
                        "take_profit": "51000",
                        "leverage": 10,
                        "confidence": 0.72,
                        "reason": "回踩EMA20后做多",
                        "created_at": utcnow().isoformat(),
                        "expires_at": (
                            utcnow() + dt.timedelta(minutes=expires_in_minutes)
                        ).isoformat(),
                    }
                ],
            )
        )
        await db.commit()


async def test_watch_plan_fires_when_price_enters_zone(monkeypatch, trader_user):
    async def available_research(symbol):
        return {"version": "test"}

    monkeypatch.setattr("aion.services.autopilot.read_research", available_research)
    await _seed_watch_plan(trader_user.id)
    monkeypatch.setattr(
        "aion.services.autopilot.latest_price",
        lambda symbol: {"price": D("50000"), "ts": utcnow()},
    )

    triggered = await _consume_watch_triggers(get_sessionmaker())
    assert triggered == {trader_user.id: {"BTCUSDT"}}

    async with get_sessionmaker()() as db:
        cfg = await db.get(AutopilotConfig, trader_user.id)
        assert cfg.watch_plans == []  # one-shot plan is consumed


async def test_watch_plan_ignores_stale_or_expired_ticks(monkeypatch, trader_user):
    await _seed_watch_plan(trader_user.id, expires_in_minutes=-1)
    monkeypatch.setattr(
        "aion.services.autopilot.latest_price",
        lambda symbol: {"price": D("50000"), "ts": utcnow() - dt.timedelta(minutes=5)},
    )

    triggered = await _consume_watch_triggers(get_sessionmaker())
    assert triggered == {}
    async with get_sessionmaker()() as db:
        cfg = await db.get(AutopilotConfig, trader_user.id)
        assert cfg.watch_plans == []  # expired plan was dropped


@pytest.mark.parametrize("outcome", ["FILLED", "PARTIALLY_FILLED", "UNKNOWN", "blocked", "missing", "risk_rejected"])
async def test_live_cycle_persists_entry_evidence_for_agent(settings, trader_user, monkeypatch, outcome):
    from types import SimpleNamespace

    from test_orchestrator import CHIEF_TRADE

    from aion.agents.schemas import TradeIntentCandidate
    from aion.core.config import TradingMode
    from aion.core.redis import get_redis
    from aion.models.agent import AgentRun
    from aion.schemas.trading import TradingSnapshotQuery
    from aion.services.trading_tools import read_agent_trading_tools

    factory = get_sessionmaker()
    marker = utcnow() - dt.timedelta(days=7)
    async with factory() as db:
        db.add(AutopilotConfig(
            user_id=trader_user.id, enabled=True, auto_execute=True,
            execution_mode="TESTNET", live_authorized_at=marker, symbols=["BTCUSDT"],
            max_trades_per_day=0, trades_today=150, trades_today_date=utcnow().date(),
        ))
        await db.commit()

    async def provider(*args):
        return object()

    async def research(symbol):
        return {"version": str(trader_user.id), "as_of": utcnow().isoformat()}

    async def analyze(**kwargs):
        assert kwargs["mode"] == "TESTNET"
        return SimpleNamespace(watch_plan=None, order_action=None, is_trade=True, confidence=0.9,
                               trade_intent=TradeIntentCandidate.model_validate(CHIEF_TRADE["trade_intent"]))

    async def risk(db, intent):
        assert intent.mode == "TESTNET"
        approved = outcome != "risk_rejected"
        row = RiskDecision(
            intent_id=intent.id, user_id=intent.user_id, symbol=intent.symbol, mode=intent.mode,
            approved=approved, reason_codes=[] if approved else ["STOP_NEW_TRADES"],
        )
        db.add(row)
        await db.flush()
        return row

    async def execute(*args, **kwargs):
        assert outcome != "risk_rejected"
        assert kwargs["mode"] == "TESTNET"
        intent, decision = kwargs["intent"], kwargs["decision"]
        assert intent.user_id == trader_user.id and decision.approved
        if outcome == "blocked":
            raise PermissionError("revoked authorization")
        if outcome == "missing":
            return None
        filled = {"FILLED": D("0.010"), "PARTIALLY_FILLED": D("0.004"), "UNKNOWN": D(0)}[outcome]
        async with factory() as db:
            order = Order(
                intent_id=intent.id, risk_decision_id=decision.id, user_id=intent.user_id,
                symbol=intent.symbol, mode=intent.mode, client_order_id=f"entry-{intent.id}",
                side=intent.side, order_type="MARKET", quantity=D("0.010"), filled_quantity=filled,
                status=outcome,
            )
            db.add(order)
            await db.commit()
        return order

    monkeypatch.setattr("aion.services.autopilot.resolve_provider_config", provider)
    monkeypatch.setattr("aion.services.autopilot.read_research", research)
    monkeypatch.setattr("aion.services.autopilot.run_analysis", analyze)
    monkeypatch.setattr("aion.services.autopilot.evaluate_intent", risk)
    monkeypatch.setattr("aion.services.trading_tools.execute_live_entry", execute)
    await run_user_cycle(factory, settings, trader_user.id)
    async with factory() as db:
        cfg = await db.get(AutopilotConfig, trader_user.id)
        assert cfg.trades_today == (151 if outcome == "FILLED" else 150)
        assert cfg.live_authorized_at == marker
        run = await db.scalar(select(AgentRun).where(AgentRun.user_id == trader_user.id))
        results = await read_agent_trading_tools(
            db, settings, user_id=trader_user.id, mode=TradingMode.TESTNET, symbol="BTCUSDT",
            queries=[TradingSnapshotQuery(name="get_risk_state")],
        )
    feedback = results[0]["data"]["last_place_order"]
    assert feedback["intent_id"] == str(run.intent_id)
    assert feedback["risk_decision_id"]
    if rejection := {
        "blocked": "EXECUTION_BLOCKED", "missing": "EXCHANGE_ACCOUNT_UNAVAILABLE", "risk_rejected": "STOP_NEW_TRADES",
    }.get(outcome):
        assert feedback["intent_status"] == "REJECTED"
        assert feedback["reason_codes"] == [rejection] and feedback["order"] is None
    else:
        assert feedback["order"]["status"] == outcome
        assert D(feedback["order"]["remaining_quantity"]) == {
            "FILLED": D(0), "PARTIALLY_FILLED": D("0.006"), "UNKNOWN": D("0.010"),
        }[outcome]
    assert await get_redis().get(f"aion:mainnet:armed:{trader_user.id}") is None


@pytest.mark.parametrize("scenario", [
    "confirmed", "veto", "revoked", "restart", "amend", "amend_revoked", "amend_recovers", "amend_cancel_pending",
])
async def test_reviewed_order_actions_run_under_the_entry_cap(settings, trader_user, monkeypatch, scenario):
    from types import SimpleNamespace

    from test_execution_engine import RULES
    from test_orchestrator import ADVERSARIAL_VETO, CHIEF_NO_TRADE, all_payloads, build

    from aion.core.config import TradingMode
    from aion.exchange.errors import ExchangeTimeout
    from aion.exchange.orders import OrderAck
    from aion.execution.engine import ExecutionEngine
    from aion.models.agent import AgentRun
    from aion.schemas.trading import AmendOrderAction, OrderStatusQuery, TradingSnapshotQuery
    from aion.services import agent_service, order_amendment, trading_tools

    factory = get_sessionmaker()
    is_amend = scenario.startswith("amend")
    async with factory() as db:
        old_run = AgentRun(
            user_id=trader_user.id, symbol="BTCUSDT", interval="15m", trigger="autopilot", mode="TESTNET",
        )
        db.add(old_run)
        await db.flush()
        intent = TradeIntent(
            user_id=trader_user.id, run_id=old_run.id, intent_key="pending-entry",
            symbol="BTCUSDT", side="BUY", position_side="LONG", order_type="LIMIT", stop_loss=D("17000"),
            expires_at=utcnow() + dt.timedelta(minutes=5), mode="TESTNET",
        )
        db.add(intent)
        await db.flush()
        order = Order(
            user_id=trader_user.id, intent_id=intent.id, client_order_id="working-entry", symbol="BTCUSDT",
            side="BUY", order_type="LIMIT", status="PARTIALLY_FILLED", quantity=D("0.010"),
            filled_quantity=D("0.004"), mode="TESTNET", price=D("20000"),
        )
        db.add_all([order, AutopilotConfig(
            user_id=trader_user.id, enabled=True, auto_execute=True, execution_mode="TESTNET",
            symbols=["BTCUSDT"], live_authorized_at=utcnow(), max_trades_per_day=1,
            trades_today=1, trades_today_date=utcnow().date(),
        )])
        if scenario == "amend_cancel_pending":
            await db.flush()
            db.add(OrderEvent(
                order_id=order.id, event_type="AGENT_CANCEL_REQUEST",
                payload={"run_id": str(old_run.id), "aborted": False},
            ))
        await db.commit()
    payloads = all_payloads()
    action = {"name": "cancel_order", "order_id": str(order.id)}
    if is_amend:
        action = {**action, "name": "amend_order", "price": "19500", "quantity": "0.008"}
    payloads["chief_decision"] = {
        **CHIEF_NO_TRADE, "reason": "entry setup changed", "order_action": action,
    }
    if scenario == "veto":
        payloads["adversarial_review"] = ADVERSARIAL_VETO
    orchestrator, gateway = build(payloads)
    original_call = gateway.call
    calls = []
    amended = False

    async def call(role, *args, **kwargs):
        if role == "adversarial_review" and scenario == "revoked":
            async with factory() as db:
                config = await db.get(AutopilotConfig, trader_user.id)
                config.live_authorized_at = None
                await db.commit()
        return await original_call(role, *args, **kwargs)

    async def provider(*_):
        return object()

    async def research(_):
        return {
            "version": str(trader_user.id), "as_of": utcnow().isoformat(),
            "inputs": {"interval": "15m"}, "conclusions": {},
        }

    async def inputs(*_, **__):
        return {"managed_positions": [{"symbol": "BTCUSDT", "side": "LONG"}]}

    async def cancel(**kwargs):
        assert kwargs["client_order_id"] == "working-entry"
        calls.append("cancel")
        if scenario == "restart":
            raise asyncio.CancelledError
        raise ExchangeTimeout("cancel response lost")

    async def query(**kwargs):
        calls.append("query")
        if is_amend:
            return OrderAck(
                symbol="BTCUSDT", status="PARTIALLY_FILLED", side="BUY", order_type="LIMIT",
                client_order_id="working-entry", executed_qty=D("0.004"),
                price=D("19500") if amended else D("20000"), orig_qty=D("0.008") if amended else D("0.010"),
            )
        return OrderAck(
            symbol="BTCUSDT", status="CANCELED", side="BUY", order_type="LIMIT", executed_qty=D("0.004"),
        )

    async def modify(**kwargs):
        nonlocal amended
        assert kwargs["client_order_id"] == "working-entry"
        calls.append("modify")
        if scenario == "amend_recovers":
            raise ExchangeTimeout("amend response lost")
        amended = True
        return await query(**kwargs)

    async def rules(*_):
        return RULES

    async def risk(*_, **kwargs):
        assert kwargs["remaining"] == D("0.004")
        if scenario == "amend_revoked":
            async with factory() as db:
                config = await db.get(AutopilotConfig, trader_user.id)
                config.live_authorized_at = None
                await db.commit()
        return SimpleNamespace(approved=True)

    async def aclose():
        pass

    async def resolve(*_, **kwargs):
        assert kwargs["allow_operator_fallback"] is False
        return SimpleNamespace(cancel_order=cancel, query_order=query, modify_order=modify, aclose=aclose)

    monkeypatch.setattr("aion.services.autopilot.resolve_provider_config", provider)
    monkeypatch.setattr("aion.services.autopilot.read_research", research)
    monkeypatch.setattr(agent_service, "build_inputs", inputs)
    monkeypatch.setattr(agent_service, "build_orchestrator", lambda *_: orchestrator)
    monkeypatch.setattr(trading_tools, "resolve_live_client", resolve)
    monkeypatch.setattr(order_amendment, "resolve_live_client", resolve)
    monkeypatch.setattr(order_amendment, "_rules", rules)
    monkeypatch.setattr(order_amendment, "evaluate_amendment", risk)
    monkeypatch.setattr(gateway, "call", call)
    scope = {
        "user_id": trader_user.id, "mode": "TESTNET", "symbol": "BTCUSDT",
        "run_id": old_run.id, "order_id": order.id,
    }
    if scenario == "restart":
        with pytest.raises(asyncio.CancelledError):
            await run_user_cycle(factory, settings, trader_user.id)
        for unrelated in [{"user_id": uuid.uuid4()}, {"mode": "MAINNET"}, {"symbol": "ETHUSDT"}]:
            blocked = await trading_tools.cancel_agent_order(factory, settings, **(scope | unrelated))
            assert blocked.reason_codes == ["ORDER_NOT_FOUND"] and blocked.order is None
        recovered = await trading_tools.cancel_agent_order(factory, settings, **scope)
        assert recovered.order is not None and recovered.order.canceled
        assert calls == ["cancel", "query"]
        return
    await run_user_cycle(factory, settings, trader_user.id)
    async with factory() as db:
        response = await trading_tools.read_agent_trading_tools(
            db, settings, user_id=trader_user.id, mode=TradingMode.TESTNET, symbol="BTCUSDT",
            queries=[TradingSnapshotQuery(name="get_risk_state")],
        )
    assert gateway.calls == ["chief_decision", "adversarial_review"]
    if is_amend:
        result = response[0]["data"]["last_amend_order"]
        if scenario == "amend_cancel_pending":
            assert calls == [] and result["outcome"] == "REJECTED"
            assert result["reason_codes"] == ["CANCELLATION_PENDING"]
            return
        if scenario == "amend_revoked":
            assert calls == ["query"]
            assert result["outcome"] == "REJECTED"
            assert result["reason_codes"] == ["LIVE_AUTHORIZATION_REQUIRED"]
            return
        if scenario == "amend_recovers":
            assert result["outcome"] == "PENDING"
            amended = True
            worker = ExecutionEngine(SimpleNamespace(query_order=query), factory)
            assert await worker.recover_pending(user_id=trader_user.id, mode="TESTNET") == 1
        replay = await order_amendment.amend_agent_order(
            factory, settings, user_id=trader_user.id, run_id=uuid.UUID(result["request_id"]),
            action=AmendOrderAction.model_validate(action),
        )
        assert replay.outcome == "APPLIED" and replay.order.remaining_quantity == D("0.004")
        assert calls.count("modify") == 1
        async with factory() as db:
            details = await trading_tools.read_agent_trading_tools(
                db, settings, user_id=trader_user.id, mode=TradingMode.TESTNET, symbol="BTCUSDT",
                queries=[OrderStatusQuery(name="get_order_status", order_id=order.id)],
            )
        assert details[0]["data"]["last_amendment"]["outcome"] == "APPLIED"
        return
    result = response[0]["data"]["last_cancel_order"]
    if scenario == "veto":
        assert calls == [] and result is None
    elif scenario == "revoked":
        assert calls == [] and result["reason_codes"] == ["LIVE_AUTHORIZATION_REQUIRED"]
    else:
        assert calls == ["cancel", "query"]
        assert result["order"]["status"] == "CANCELED"
        assert D(result["order"]["filled_quantity"]) == D("0.004")
        assert D(result["order"]["remaining_quantity"]) == D("0.006")


@pytest.mark.parametrize("scenario", [
    "close", "hedge_close", "reduce", "pending", "revoked", "below_minimum", "risk_refused",
])
async def test_reviewed_agent_exit_uses_durable_reduce_order(settings, trader_user, monkeypatch, scenario):
    from types import SimpleNamespace

    from test_execution_engine import RULES
    from test_orchestrator import CHIEF_NO_TRADE, all_payloads, build

    from aion.core.config import TradingMode
    from aion.exchange.orders import OrderAck
    from aion.models.autopilot import LivePosition
    from aion.models.market import MarketSymbol
    from aion.schemas.trading import ClosePositionAction, TradingSnapshotQuery
    from aion.services import agent_service, live_trading, trading_tools

    factory = get_sessionmaker()
    position = LivePosition(
        user_id=trader_user.id, mode="TESTNET", symbol="BTCUSDT", position_side="LONG",
        quantity=D("0.010"), entry_price=D("20000"), stop_loss=D("19800"), sl_order_id="old-stop",
    )
    async with factory() as db:
        db.add_all([position, AutopilotConfig(
            user_id=trader_user.id, enabled=True, auto_execute=True, execution_mode="TESTNET",
            symbols=["BTCUSDT"], live_authorized_at=utcnow(),
        )])
        if scenario == "risk_refused":
            db.add(MarketSymbol(
                symbol="ETHUSDT", base_asset="ETH", quote_asset="USDT", tick_size=D(".01"), step_size=D(".001"),
                min_qty=D(".001"), max_qty=D("1000"), min_notional=D(5), is_allowed=True,
            ))
        await db.commit()

    percentage = {"reduce": 55, "revoked": 55, "below_minimum": 1}.get(scenario, 100)
    action = ClosePositionAction(
        name="close_position", position_id=position.id, percentage=percentage,
    )
    payloads = all_payloads()
    payloads["chief_decision"] = {
        **CHIEF_NO_TRADE, "reason": "reduce exposure", "order_action": action.model_dump(mode="json"),
    }
    orchestrator, gateway = build(payloads)
    orders = []
    canceled = []
    hedge = scenario == "hedge_close"

    async def provider(*_):
        return object()

    async def research(_):
        return {
            "version": str(trader_user.id), "as_of": utcnow().isoformat(),
            "inputs": {"interval": "15m"}, "conclusions": {},
        }

    async def inputs(*_, **__):
        return {"managed_positions": [{"position_id": str(position.id), "side": "LONG"}]}

    async def positions(**_):
        return [SimpleNamespace(
            symbol="BTCUSDT", position_side="LONG" if hedge else "BOTH", quantity=D("0.010"), abs_quantity=D("0.010"),
        )]

    async def rules(*_):
        if scenario == "revoked":
            async with factory() as db:
                cfg = await db.get(AutopilotConfig, trader_user.id)
                cfg.live_authorized_at = None
                await db.commit()
        return RULES

    async def query(**_):
        latest = orders[-1]
        return OrderAck(
            symbol="BTCUSDT", side="SELL", order_type="MARKET", order_id="exit-ack",
            client_order_id=latest["client_order_id"], orig_qty=latest["quantity"],
            status="NEW" if scenario == "pending" else "FILLED",
            executed_qty=D(0) if scenario == "pending" else latest["quantity"],
            avg_price=D(0) if scenario == "pending" else D("19950"),
        )

    async def submit(**kwargs):
        assert kwargs["reduce_only"] is (not hedge) and kwargs["side"] == "SELL"
        assert kwargs["position_side"] == ("LONG" if hedge else "BOTH")
        assert kwargs["quantity"] == (D("0.005") if scenario == "reduce" else D("0.010"))
        orders.append(kwargs)
        return await query()

    async def cancel(**kwargs):
        canceled.append(kwargs["order_id"])

    async def open_orders(**_):
        return [OrderAck(
            symbol="BTCUSDT", side="SELL", order_type="STOP_MARKET", status="NEW", order_id="old-stop",
            position_side="LONG", stop_price=D("19800"), close_position=True,
        )]

    async def trades(**_):
        return []

    async def aclose():
        pass

    async def resolve(*_, **kwargs):
        assert kwargs["allow_operator_fallback"] is False
        return SimpleNamespace(
            positions=positions, new_order=submit, query_order=query, cancel_order=cancel,
            user_trades=trades, open_orders=open_orders, open_algo_orders=trades, aclose=aclose,
        )

    monkeypatch.setattr("aion.services.autopilot.resolve_provider_config", provider)
    monkeypatch.setattr("aion.services.autopilot.read_research", research)
    monkeypatch.setattr(agent_service, "build_inputs", inputs)
    monkeypatch.setattr(agent_service, "build_orchestrator", lambda *_: orchestrator)
    monkeypatch.setattr(live_trading, "resolve_live_client", resolve)
    monkeypatch.setattr(live_trading, "_rules", rules)
    await run_user_cycle(factory, settings, trader_user.id)

    async with factory() as db:
        risks = await trading_tools.read_agent_trading_tools(
            db, settings, user_id=trader_user.id, mode=TradingMode.TESTNET, symbol="BTCUSDT",
            queries=[TradingSnapshotQuery(name="get_risk_state")],
        )
        decision = await db.scalar(select(RiskDecision).where(RiskDecision.user_id == trader_user.id))
    report = risks[0]["data"]["last_close_position"]
    assert gateway.calls == ["chief_decision", "adversarial_review"]
    closed = scenario in {"close", "hedge_close"}
    assert report["outcome"] == (
        "CLOSED" if closed else {"reduce": "REDUCED", "pending": "PENDING"}.get(scenario, "REJECTED")
    )
    assert D(report["remaining_position_quantity"]) == (
        D(0) if closed else D(".005") if scenario == "reduce" else D(".010")
    )
    assert canceled == (["old-stop"] if closed else [])
    if rejection := {
        "revoked": "LIVE_AUTHORIZATION_REQUIRED", "below_minimum": "EXIT_QUANTITY_BELOW_MINIMUM",
        "risk_refused": "SYMBOL_NOT_ALLOWED",
    }.get(scenario):
        assert orders == [] and report["reason_codes"] == [rejection]
        if scenario == "risk_refused":
            assert decision is not None and not decision.approved
        return
    assert decision is not None and decision.approved
    run_id = uuid.UUID(report["request_id"])
    replay = await trading_tools.close_agent_position(factory, settings, user_id=trader_user.id, run_id=run_id, action=action)
    assert replay.outcome == report["outcome"] and len(orders) == 1
    blocked = await trading_tools.close_agent_position(factory, settings, user_id=uuid.uuid4(), run_id=run_id, action=action)
    assert blocked.reason_codes == ["POSITION_NOT_FOUND"]
    if scenario == "reduce":
        changed = await trading_tools.close_agent_position(
            factory, settings, user_id=trader_user.id, run_id=run_id, action=action.model_copy(update={"percentage": 60}),
        )
        assert changed.reason_codes == ["EXIT_REQUEST_CONFLICT"] and len(orders) == 1


@pytest.mark.parametrize("scenario", ["verify", "repair", "pending", "revoked", "size_mismatch"])
async def test_reviewed_agent_protection_verifies_or_repairs(settings, trader_user, monkeypatch, scenario):
    from types import SimpleNamespace

    from test_orchestrator import CHIEF_NO_TRADE, all_payloads, build

    from aion.core.config import TradingMode
    from aion.exchange.errors import ExchangeTimeout
    from aion.exchange.orders import OrderAck
    from aion.models.autopilot import LivePosition
    from aion.schemas.trading import ManageProtectiveOrdersAction, TradingSnapshotQuery
    from aion.services import agent_service, live_trading, trading_tools

    factory = get_sessionmaker()
    position = LivePosition(
        user_id=trader_user.id, mode="TESTNET", symbol="BTCUSDT", position_side="LONG",
        quantity=D("0.01"), entry_price=D("20000"), stop_loss=D("19000"),
    )
    async with factory() as db:
        db.add_all([position, AutopilotConfig(
            user_id=trader_user.id, enabled=True, auto_execute=True, execution_mode="TESTNET",
            symbols=["BTCUSDT"], live_authorized_at=utcnow(),
        )])
        await db.commit()
    action = ManageProtectiveOrdersAction(
        name="manage_protective_orders", position_id=position.id, operation="VERIFY" if scenario == "verify" else "REPAIR",
    )
    payloads = all_payloads()
    payloads["chief_decision"] = {
        **CHIEF_NO_TRADE, "reason": "check stop protection", "order_action": action.model_dump(mode="json"),
    }
    orchestrator, gateway = build(payloads)
    writes = []
    evaluate = live_trading.evaluate_exit_intent

    async def provider(*_):
        return object()

    async def research(_):
        return {
            "version": str(trader_user.id), "as_of": utcnow().isoformat(),
            "inputs": {"interval": "15m"}, "conclusions": {},
        }

    async def inputs(*_, **__):
        return {"managed_positions": [{"position_id": str(position.id), "side": "LONG"}]}

    async def risk(*args):
        decision = await evaluate(*args)
        if scenario == "revoked":
            async with factory() as db:
                cfg = await db.get(AutopilotConfig, trader_user.id)
                cfg.live_authorized_at = None
                await db.commit()
        return decision

    async def empty(**_):
        return []

    async def positions(**_):
        quantity = D("0.02") if scenario == "size_mismatch" else D("0.01")
        return [SimpleNamespace(
            symbol="BTCUSDT", position_side="LONG", quantity=quantity, abs_quantity=quantity,
        )]

    async def query(**_):
        if scenario == "pending":
            raise ExchangeTimeout("protective order unavailable")
        return OrderAck(
            symbol="BTCUSDT", status="NEW", side="SELL", order_type="STOP_MARKET",
            order_id="algo:55", client_order_id=writes[0], position_side="LONG",
            stop_price=D("19000"), close_position=True,
        )

    async def submit(**params):
        assert params["close_position"] is True and params["stop_price"] == D("19000")
        writes.append(params["client_order_id"])
        return await query()

    async def aclose():
        pass

    async def resolve(*_, **kwargs):
        assert kwargs["allow_operator_fallback"] is False
        return SimpleNamespace(
            open_orders=empty, open_algo_orders=empty, new_order=submit, query_order=query,
            query_algo_order=query, positions=positions, aclose=aclose,
        )

    monkeypatch.setattr("aion.services.autopilot.resolve_provider_config", provider)
    monkeypatch.setattr("aion.services.autopilot.read_research", research)
    monkeypatch.setattr(agent_service, "build_inputs", inputs)
    monkeypatch.setattr(agent_service, "build_orchestrator", lambda *_: orchestrator)
    monkeypatch.setattr(live_trading, "evaluate_exit_intent", risk)
    monkeypatch.setattr(trading_tools, "resolve_live_client", resolve)
    await run_user_cycle(factory, settings, trader_user.id)
    async with factory() as db:
        risk_state = await trading_tools.read_agent_trading_tools(
            db, settings, user_id=trader_user.id, mode=TradingMode.TESTNET, symbol="BTCUSDT",
            queries=[TradingSnapshotQuery(name="get_risk_state")],
        )
        decision = await db.scalar(select(RiskDecision).where(RiskDecision.user_id == trader_user.id))
    report = risk_state[0]["data"]["last_protection"]
    assert gateway.calls == ["chief_decision", "adversarial_review"]
    assert report["outcome"] == {"verify": "INCOMPLETE", "repair": "ACTIVE", "pending": "PENDING"}.get(scenario, "REJECTED")
    assert len(writes) == int(scenario in {"repair", "pending"})
    assert (decision is not None and decision.approved) == (scenario not in {"verify", "size_mismatch"})
    if scenario == "repair":
        assert report["stop_loss_order_id"] == "algo:55"
    if scenario == "revoked":
        assert report["reason_codes"] == ["LIVE_AUTHORIZATION_REQUIRED"]
    if scenario == "size_mismatch":
        assert report["reason_codes"] == ["POSITION_RECONCILIATION_REQUIRED"]
    if scenario in {"repair", "pending"}:
        replay = await trading_tools.manage_agent_protection(
            factory, settings, user_id=trader_user.id, run_id=uuid.UUID(report["request_id"]), action=action,
        )
        assert replay.outcome == report["outcome"] and len(writes) == 1
    refused = await trading_tools.manage_agent_protection(
        factory, settings, user_id=uuid.uuid4(), run_id=uuid.UUID(report["request_id"]), action=action,
    )
    assert refused.reason_codes == ["POSITION_NOT_FOUND"]


@pytest.mark.parametrize("scenario", [
    "adjust_stop", "adjust_profit", "widen_stop", "wrong_trigger_side",
    "post_timeout", "cancel_timeout", "unverified_new", "rejected",
])
async def test_agent_adjustment_verifies_new_protection_before_cancel(settings, trader_user, monkeypatch, scenario):
    from types import SimpleNamespace

    from test_execution_engine import RULES

    from aion.exchange.errors import BinanceAPIError, ExchangeTimeout
    from aion.exchange.orders import OrderAck
    from aion.models.agent import AgentRun
    from aion.models.autopilot import LivePosition
    from aion.schemas.trading import ManageProtectiveOrdersAction
    from aion.services import live_trading, trading_tools

    factory = get_sessionmaker()
    take_profit = scenario == "adjust_profit"
    order_type = "TAKE_PROFIT_MARKET" if take_profit else "STOP_MARKET"
    old_trigger = D("21000") if take_profit else D("19000")
    target = {"adjust_profit": D("21500"), "widen_stop": D("18800"), "wrong_trigger_side": D("20100")}.get(
        scenario, D("19200"),
    )
    position = LivePosition(
        user_id=trader_user.id, mode="TESTNET", symbol="BTCUSDT", position_side="LONG",
        quantity=D("0.01"), entry_price=D("20000"), protection_status="ACTIVE",
        stop_loss=None if take_profit else old_trigger, sl_order_id=None if take_profit else "algo:11",
        take_profit=old_trigger if take_profit else None, tp_order_id="algo:11" if take_profit else None,
    )
    run = AgentRun(user_id=trader_user.id, symbol="BTCUSDT", interval="15m", trigger="autopilot", mode="TESTNET")
    old_order = Order(
        user_id=trader_user.id, mode="TESTNET", symbol="BTCUSDT", side="SELL", position_side="LONG",
        purpose="PROTECTIVE", order_type=order_type, reduce_only=True, quantity=D(0), stop_price=old_trigger,
        client_order_id="old-protection", exchange_order_id="algo:11", status="ACKNOWLEDGED",
    )
    async with factory() as db:
        db.add_all([position, run, old_order, AutopilotConfig(
            user_id=trader_user.id, enabled=True, auto_execute=True, execution_mode="TESTNET",
            symbols=["BTCUSDT"], live_authorized_at=utcnow(),
        )])
        await db.commit()
    action = ManageProtectiveOrdersAction(
        name="manage_protective_orders", position_id=position.id, operation="ADJUST",
        leg="TP" if take_profit else "SL", trigger_price=target,
    )
    calls: list[str] = []
    client_order_id = None
    new_visible = scenario != "post_timeout"
    old_status = "NEW"

    def ack(*, old: bool) -> OrderAck:
        return OrderAck(
            symbol="BTCUSDT", position_side="LONG", side="SELL", order_type=order_type, close_position=True,
            order_id="algo:11" if old else "algo:22", client_order_id="old-protection" if old else client_order_id,
            stop_price=old_trigger if old else target,
            status=old_status if old else "TRIGGERED" if scenario == "unverified_new" else "NEW",
        )

    async def query(**kwargs):
        if kwargs.get("order_id") == "algo:11":
            return ack(old=True)
        assert kwargs.get("order_id") == "algo:22" or kwargs.get("client_order_id") == client_order_id
        if not new_visible:
            raise ExchangeTimeout("replacement not visible")
        calls.append("verify_new")
        return ack(old=False)

    async def submit(**kwargs):
        nonlocal client_order_id
        assert kwargs["stop_price"] == target and kwargs["order_type"] == order_type
        calls.append("submit")
        client_order_id = kwargs["client_order_id"]
        if scenario == "rejected":
            raise BinanceAPIError(-4130, "old order exists")
        if scenario == "post_timeout":
            raise ExchangeTimeout("submit reply lost")
        return OrderAck(
            symbol="BTCUSDT", position_side="LONG", side="SELL", order_type=order_type, close_position=True,
            order_id="algo:22", client_order_id=client_order_id, stop_price=target, status="NEW",
        )

    async def cancel(**kwargs):
        nonlocal old_status
        assert kwargs["order_id"] == "algo:11" and calls[-1] == "verify_new"
        calls.append("cancel")
        if scenario == "cancel_timeout":
            raise ExchangeTimeout("cancel reply lost")
        old_status = "CANCELED"
        return ack(old=True)

    async def positions(**_):
        return [SimpleNamespace(symbol="BTCUSDT", position_side="LONG", quantity=D("0.01"), abs_quantity=D("0.01"))]

    async def open_algo_orders(**_):
        orders = [ack(old=True)] if old_status == "NEW" else []
        if new_visible and client_order_id and scenario != "rejected":
            orders.append(ack(old=False))
        return orders

    async def empty(**_):
        return []

    async def ticker(symbol):
        return SimpleNamespace(symbol=symbol, price=D("20000"), time_ms=int(utcnow().timestamp() * 1000))

    async def rules(*_):
        return RULES

    async def close():
        pass

    broker = SimpleNamespace(
        positions=positions, open_orders=empty, open_algo_orders=open_algo_orders, ticker_price=ticker,
        new_order=submit, query_order=query, query_algo_order=query, cancel_order=cancel, aclose=close,
    )

    async def resolve(*_, **__):
        return broker

    monkeypatch.setattr(trading_tools, "resolve_live_client", resolve)
    monkeypatch.setattr(live_trading, "_rules", rules)
    result = await trading_tools.manage_agent_protection(factory, settings, user_id=trader_user.id, run_id=run.id, action=action)
    chosen_trigger = result.take_profit if take_profit else result.stop_loss
    if scenario in {"widen_stop", "wrong_trigger_side", "rejected"}:
        assert result.outcome == "REJECTED" and "cancel" not in calls
        if scenario == "rejected":
            assert chosen_trigger == old_trigger and result.reason_codes == ["-4130"]
        else:
            assert calls == [] and result.reason_codes == [
                "STOP_LOSS_WIDENS_RISK" if scenario == "widen_stop" else "INVALID_TRIGGER_DIRECTION"
            ]
        return
    if scenario in {"post_timeout", "cancel_timeout", "unverified_new"}:
        assert result.outcome == "PENDING"
        if scenario == "post_timeout":
            assert chosen_trigger == old_trigger and calls == ["submit"]
            new_visible = True
        elif scenario == "cancel_timeout":
            old_status = "CANCELED"
        else:
            assert "cancel" not in calls
            return
        assert await live_trading.ensure_protection(broker, factory, position.id)
    replay = await trading_tools.manage_agent_protection(factory, settings, user_id=trader_user.id, run_id=run.id, action=action)
    assert replay.outcome == "ACTIVE" and calls.count("submit") == calls.count("cancel") == 1
    assert (replay.take_profit if take_profit else replay.stop_loss) == target
    async with factory() as db:
        assert (await db.get(Order, old_order.id)).status == "CANCELED"


async def test_concurrent_paper_closes_book_one_outcome(trader_user):
    await _seed_price("BTCUSDT", "50000")
    intent, decision = await _make_intent(trader_user.id)
    broker = PaperBroker(get_sessionmaker())
    async with get_sessionmaker()() as db:
        await broker.submit_entry(db, intent, decision)
        await db.commit()

    both_loaded = asyncio.Barrier(2)

    async def close():
        async with get_sessionmaker()() as db:
            pos = await db.scalar(select(PaperPosition).where(PaperPosition.intent_id == intent.id))
            await both_loaded.wait()
            try:
                await broker.close_position(db, pos, exit_price=D("50000"), reason="MANUAL")
            except ValueError as exc:
                assert "already closed" in str(exc)
                return False
            await db.commit()
            return True

    assert sorted(await asyncio.wait_for(asyncio.gather(close(), close()), timeout=10)) == [False, True]
    async with get_sessionmaker()() as db:
        assert len((await db.scalars(select(TradeOutcome))).all()) == 1
        assert len((await db.scalars(select(Order).where(Order.purpose == "EXIT"))).all()) == 1


async def test_paper_outcome_migration_round_trip_uses_recorded_commissions(trader_user):
    from pathlib import Path

    from alembic.config import Config
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from alembic.script import ScriptDirectory

    await _seed_price("BTCUSDT", "50000")
    intent, decision = await _make_intent(trader_user.id)
    broker = PaperBroker(get_sessionmaker())
    async with get_sessionmaker()() as db:
        await broker.submit_entry(db, intent, decision)
        position = await db.scalar(select(PaperPosition).where(PaperPosition.intent_id == intent.id))
        outcome = await broker.close_position(db, position, exit_price=D("50010"), reason="MANUAL")
        await db.flush()
        await db.refresh(outcome)
        expected = (outcome.pnl_usd, outcome.fee_usd, outcome.r_multiple)
        config = Config()
        config.set_main_option("script_location", str(Path(__file__).parents[1] / "alembic"))
        migration = ScriptDirectory.from_config(config).get_revision("e319c6f2987a").module

        def apply(connection, operation):
            with Operations.context(MigrationContext.configure(connection)):
                operation()

        connection = await db.connection()
        await connection.run_sync(apply, migration.downgrade)
        await db.refresh(outcome)
        assert outcome.pnl_usd > expected[0]
        assert outcome.fee_usd < expected[1]
        for _ in range(2):
            await connection.run_sync(apply, migration.upgrade)
            await db.refresh(outcome)
            assert outcome.pnl_usd == pytest.approx(expected[0], abs=D("0.0000001"))
            assert outcome.fee_usd == pytest.approx(expected[1], abs=D("0.0000001"))
            assert outcome.r_multiple == expected[2]


async def test_paper_entry_requires_current_matching_decision_and_serializes_retries(trader_user):
    await _seed_price("BTCUSDT", "50000")
    intent, decision = await _make_intent(trader_user.id)
    other, other_decision = await _make_intent(trader_user.id)
    broker = PaperBroker(get_sessionmaker())
    async with get_sessionmaker()() as db:
        assert await broker.submit_entry(db, intent, other_decision) is None
        stale = await db.get(TradeIntent, other.id)
        stale.expires_at = utcnow() - dt.timedelta(minutes=1)
        await db.flush()
        assert await broker.submit_entry(db, other, other_decision) is None
        assert stale.status == "EXPIRED"
        await db.commit()

    barrier = asyncio.Barrier(2)

    async def submit():
        async with get_sessionmaker()() as db:
            await barrier.wait()
            order = await broker.submit_entry(db, intent, decision)
            await db.commit()
            return order.id

    first, retry = await asyncio.wait_for(asyncio.gather(submit(), submit()), timeout=10)
    assert first == retry
    async with get_sessionmaker()() as db:
        assert len((await db.scalars(select(PaperPosition))).all()) == 1
        assert len((await db.scalars(select(Fill))).all()) == 1


async def test_attribution_persists_execution_modes_and_filters_before_recent_limit(client, trader_user, login):
    from aion.models import LivePosition
    from aion.services.live_trading import _record_live_close

    now = utcnow()
    async with get_sessionmaker()() as db:
        for mode in ("TESTNET", "MAINNET"):
            position = LivePosition(
                user_id=trader_user.id, mode=mode, symbol="BTCUSDT", position_side="LONG",
                quantity=1, entry_price=100, opened_at=now - dt.timedelta(hours=1),
            )
            db.add(position)
            await db.flush()
            await _record_live_close(db, position, reason="TP", exit_price=D(102), realized=None, exit_fee=D("0.1"))
        for idx in range(204):
            unknown = idx < 3
            db.add(TradeOutcome(
                user_id=trader_user.id, mode="UNKNOWN" if unknown else "PAPER",
                symbol="ETHUSDT" if unknown else "BTCUSDT", position_side="LONG",
                quantity=1, entry_price=10, exit_price=9, pnl_usd=-1, fee_usd=0, exit_reason="SL",
                opened_at=now, closed_at=now + dt.timedelta(minutes=1, seconds=idx),
            ))
        await db.commit()
    headers = await login("trader", "Aion-Trader-Passw0rd!")
    for mode in ("TESTNET", "MAINNET", "UNKNOWN"):
        res = await client.post("/api/v1/learning/attribution", params={"mode": mode}, headers=headers)
        assert res.status_code == 200, res.text
        data = res.json()
        assert data["mode_counts"] == {mode: 3 if mode == "UNKNOWN" else 1}
        assert data["buckets"][0]["mode"] == mode
        assert data["spawned_task_ids"] == []

    # Exercise the real migration using old rows with no mode column. Only the
    # two recorded exchange-position closes have corroborating historical data.
    from pathlib import Path

    from alembic.config import Config
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from alembic.script import ScriptDirectory
    from sqlalchemy import func

    config = Config()
    config.set_main_option("script_location", str(Path(__file__).parents[1] / "alembic"))
    migration = ScriptDirectory.from_config(config).get_revision("f320e4890b32").module

    def migrate(connection):
        with Operations.context(MigrationContext.configure(connection)):
            migration.downgrade()
            migration.upgrade()

    async with get_sessionmaker()() as db:
        await (await db.connection()).run_sync(migrate)
        counts = await db.execute(select(TradeOutcome.mode, func.count()).group_by(TradeOutcome.mode))
        assert dict(counts.all()) == {"TESTNET": 1, "MAINNET": 1, "UNKNOWN": 204}
