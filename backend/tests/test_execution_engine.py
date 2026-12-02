"""Execution engine tests with an offline fake exchange.

The fake broker mimics the client interface, so no socket is ever opened.
A second, optional test uses ``httpx.MockTransport`` to prove the wire-level
behaviour: one POST, then exactly one GET, never a resend.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select

from aion.exchange.errors import BinanceAPIError, ExchangeTimeout
from aion.exchange.orders import OrderAck
from aion.exchange.symbols import SymbolRules
from aion.execution.engine import (
    ExecutionEngine,
    ProtectionMissing,
    RiskNotApproved,
    build_client_order_id,
)
from aion.models.autopilot import AutopilotConfig, LivePosition, TradeOutcome
from aion.models.trading import Fill, Order, OrderEvent, RiskDecision, TradeIntent

D = Decimal
NOW = dt.datetime(2026, 1, 1, 12, 0, tzinfo=dt.UTC)

RULES = SymbolRules(
    symbol="BTCUSDT",
    tick_size=D("0.1"),
    step_size=D("0.001"),
    min_qty=D("0.001"),
    min_notional=D("5"),
    price_precision=2,
    quantity_precision=3,
)


# --------------------------------------------------------------------- fakes
class FakeResult:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> FakeResult:
        return self

    def first(self) -> Any | None:
        return self._rows[0] if self._rows else None

    def all(self) -> list[Any]:
        return list(self._rows)


class FakeSession:
    def __init__(self) -> None:
        self.orders: list[Order] = []
        self.added: list[Any] = []
        self.commits = 0

    async def __aenter__(self) -> FakeSession:
        return self

    async def __aexit__(self, *exc_info: object) -> bool:
        return False

    def add(self, obj: Any) -> None:
        self.added.append(obj)
        if isinstance(obj, Order):
            self.orders.append(obj)

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        self.commits += 1

    async def execute(self, statement: Any) -> FakeResult:
        wanted = {
            value
            for value in statement.compile().params.values()
            if isinstance(value, str)
        }
        return FakeResult([order for order in self.orders if order.client_order_id in wanted])


class FakeBroker:
    def __init__(self) -> None:
        self.new_order_calls = 0
        self.query_calls = 0
        self.cancel_calls = 0
        self.new_order_error: Exception | None = None
        self.query_error: Exception | None = None
        self.cancel_error: Exception | None = None
        self.new_order_ack: OrderAck | None = None
        self.query_ack: OrderAck | None = None
        self.cancel_ack: OrderAck | None = None
        self.open_orders_result: list[OrderAck] = []
        self.sent: dict[str, Any] = {}

    @staticmethod
    def _default_ack(status: str = "NEW") -> OrderAck:
        return OrderAck(
            symbol="BTCUSDT",
            status=status,
            side="BUY",
            order_type="MARKET",
            order_id="9001",
            orig_qty=D("0.01"),
            raw={"orderId": 9001, "status": status},
        )

    async def new_order(self, **params: Any) -> OrderAck:
        self.new_order_calls += 1
        self.sent = params
        if self.new_order_error is not None:
            raise self.new_order_error
        return self.new_order_ack or self._default_ack()

    async def query_order(
        self, *, symbol: str, order_id: str | None = None, client_order_id: str | None = None
    ) -> OrderAck:
        self.query_calls += 1
        if self.query_error is not None:
            raise self.query_error
        return self.query_ack or self._default_ack()

    async def cancel_order(
        self, *, symbol: str, order_id: str | None = None, client_order_id: str | None = None
    ) -> OrderAck:
        self.cancel_calls += 1
        if self.cancel_error is not None:
            raise self.cancel_error
        return self.cancel_ack or self._default_ack("CANCELED")

    async def open_orders(self, symbol: str | None = None) -> list[OrderAck]:
        return list(self.open_orders_result)

    async def open_algo_orders(self, symbol: str | None = None) -> list[OrderAck]:
        return []


# ------------------------------------------------------------------ fixtures
def make_intent(**overrides: Any) -> TradeIntent:
    base: dict[str, Any] = {
        "id": uuid.UUID("12345678-1234-5678-1234-567812345678"),
        "intent_key": "k-1",
        "symbol": "BTCUSDT",
        "side": "BUY",
        "position_side": "LONG",
        "intent_type": "ENTRY",
        "order_type": "MARKET",
        "quantity": D("0.0109"),
        "requested_leverage": 5,
        "time_in_force": "GTC",
        "mode": "TESTNET",
        "expires_at": NOW + dt.timedelta(minutes=5),
    }
    base.update(overrides)
    return TradeIntent(**base)


def make_decision(approved: bool = True) -> RiskDecision:
    decision = RiskDecision(
        id=uuid.uuid4(),
        symbol="BTCUSDT",
        approved=approved,
        reason_codes=[],
        checked_limits={},
        risk_snapshot={},
        mode="TESTNET",
        decided_at=NOW,
    )
    return decision


def run(coro: Any) -> Any:
    return asyncio.run(coro)


# --------------------------------------------------------------------- tests
def test_submit_persists_events_and_quantizes() -> None:
    broker = FakeBroker()
    session = FakeSession()
    engine = ExecutionEngine(broker, lambda: session)
    intent = make_intent()

    order = run(engine.submit(intent, make_decision(), RULES))

    assert order.status == "ACKNOWLEDGED"
    assert order.exchange_order_id == "9001"
    assert order.quantity == D("0.010")
    assert order.client_order_id == build_client_order_id(intent.id, 1)
    assert broker.new_order_calls == 1
    events = [obj.event_type for obj in session.added if isinstance(obj, OrderEvent)]
    assert events == ["VALIDATED", "SUBMIT_REQUEST", "EXCHANGE_ACK"]
    assert session.commits == 2


def test_timeout_queries_order_instead_of_resending() -> None:
    broker = FakeBroker()
    broker.new_order_error = ExchangeTimeout("network timeout")
    broker.query_ack = OrderAck(
        symbol="BTCUSDT",
        status="FILLED",
        side="BUY",
        order_type="MARKET",
        order_id="9002",
        orig_qty=D("0.01"),
        executed_qty=D("0.01"),
        avg_price=D("20000"),
        raw={"orderId": 9002, "status": "FILLED"},
    )
    session = FakeSession()
    engine = ExecutionEngine(broker, lambda: session)

    order = run(engine.submit(make_intent(), make_decision(), RULES))

    assert broker.new_order_calls == 1
    assert broker.query_calls == 1
    assert order.status == "FILLED"
    assert order.filled_quantity == D("0.01")
    assert session.orders[0].exchange_order_id == "9002"


def test_timeout_without_confirmation_becomes_unknown() -> None:
    broker = FakeBroker()
    broker.new_order_error = ExchangeTimeout("network timeout")
    broker.query_error = ExchangeTimeout("query timeout")
    session = FakeSession()
    engine = ExecutionEngine(broker, lambda: session)

    order = run(engine.submit(make_intent(), make_decision(), RULES))

    assert order.status == "UNKNOWN"
    assert broker.new_order_calls == 1
    assert broker.query_calls == 1
    assert len(engine.recovery_queue) == 1
    assert engine.recovery_queue[0].client_order_id == order.client_order_id


def test_client_order_id_is_stable_and_idempotent() -> None:
    broker = FakeBroker()
    session = FakeSession()
    engine = ExecutionEngine(broker, lambda: session)
    intent = make_intent()
    decision = make_decision()

    first = run(engine.submit(intent, decision, RULES))
    second = run(engine.submit(intent, decision, RULES))

    assert first.id == second.id
    assert broker.new_order_calls == 1
    assert len(session.orders) == 1
    assert build_client_order_id(intent.id, 2) != build_client_order_id(intent.id, 1)


def test_non_retryable_rejection_marks_order_rejected() -> None:
    broker = FakeBroker()
    broker.new_order_error = BinanceAPIError(-2010, "insufficient margin", http_status=400)
    session = FakeSession()
    engine = ExecutionEngine(broker, lambda: session)

    order = run(engine.submit(make_intent(), make_decision(), RULES))

    assert order.status == "REJECTED"
    assert order.error_code == "-2010"
    assert broker.query_calls == 0


def test_risk_rejection_is_never_sent() -> None:
    broker = FakeBroker()
    engine = ExecutionEngine(broker, lambda: FakeSession())

    with pytest.raises(RiskNotApproved):
        run(engine.submit(make_intent(), make_decision(approved=False), RULES))
    assert broker.new_order_calls == 0


def test_precision_failure_rejects_before_sending() -> None:
    broker = FakeBroker()
    session = FakeSession()
    engine = ExecutionEngine(broker, lambda: session)

    order = run(engine.submit(make_intent(quantity=D("0.0004")), make_decision(), RULES))

    assert order.status == "REJECTED"
    assert order.error_code == "VALIDATION_FAILED"
    assert broker.new_order_calls == 0


def test_verify_protection_detects_missing_stop() -> None:
    broker = FakeBroker()
    engine = ExecutionEngine(broker, lambda: FakeSession())
    order = run(engine.submit(make_intent(), make_decision(), RULES))

    broker.open_orders_result = []
    missing = run(engine.verify_protection(order))
    assert isinstance(missing, ProtectionMissing)
    assert missing.reason == "no_stop_order"

    broker.open_orders_result = [
        OrderAck(
            symbol="BTCUSDT",
            status="NEW",
            side="SELL",
            order_type="STOP_MARKET",
            order_id="9100",
            orig_qty=D("0.01"),
            reduce_only=True,
            close_position=False,
            position_side="LONG",
        )
    ]
    assert run(engine.verify_protection(order)) is None

    broker.open_orders_result[0] = OrderAck(
        symbol="BTCUSDT",
        status="NEW",
        side="SELL",
        order_type="STOP_MARKET",
        order_id="9100",
        orig_qty=D("0.001"),
        reduce_only=True,
        position_side="LONG",
    )
    mismatch = run(engine.verify_protection(order))
    assert mismatch is not None
    assert mismatch.reason == "stop_quantity_mismatch"


def test_cancel_transitions_to_canceled() -> None:
    broker = FakeBroker()
    session = FakeSession()
    engine = ExecutionEngine(broker, lambda: session)
    order = run(engine.submit(make_intent(), make_decision(), RULES))

    canceled = run(engine.cancel(order))

    assert canceled.status == "CANCELED"
    assert broker.cancel_calls == 1


def test_cancel_timeout_marks_unknown() -> None:
    broker = FakeBroker()
    session = FakeSession()
    engine = ExecutionEngine(broker, lambda: session)
    order = run(engine.submit(make_intent(), make_decision(), RULES))

    broker.cancel_error = ExchangeTimeout("cancel timeout")
    result = run(engine.cancel(order))

    assert result.status == "UNKNOWN"
    assert len(engine.recovery_queue) == 1


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("scenario", [
    "applied", "timeout", "risk_refused", "filled_during_amend", "restart_applied", "restart_terminal",
])
async def test_amend_execution_records_request_and_never_replays_ambiguous_write(
    client, auth_headers, admin_user, db_session, monkeypatch, scenario,
) -> None:
    from aion.core.db import get_sessionmaker
    from aion.models.base import utcnow
    from aion.services import order_amendment

    intent = make_intent(user_id=admin_user.id, order_type="LIMIT", stop_loss=D("17000"))
    db_session.add(intent)
    await db_session.flush()
    order = Order(
        user_id=admin_user.id, intent_id=intent.id, client_order_id="amend-execution",
        exchange_order_id="42", symbol="BTCUSDT", side="BUY", order_type="LIMIT",
        status="ACKNOWLEDGED", mode="TESTNET", quantity=D("0.010"), price=D("20000"),
    )
    db_session.add_all([order, AutopilotConfig(
        user_id=admin_user.id, enabled=True, auto_execute=True, execution_mode="TESTNET",
        live_authorized_at=utcnow(),
    )])
    await db_session.commit()
    calls = []
    recovered_ack = None
    ambiguous = scenario in {"timeout", "restart_applied", "restart_terminal"}

    def ack(price, quantity, *, status="NEW", filled=D(0), client_order_id="amend-execution"):
        return OrderAck(
            symbol="BTCUSDT", status=status, side="BUY", order_type="LIMIT", order_id="42",
            client_order_id=client_order_id, orig_qty=D(quantity), price=D(price), executed_qty=filled,
        )

    async def query_order(**kwargs):
        calls.append("query")
        assert kwargs["order_id"] == "42" or kwargs["client_order_id"] == "amend-execution"
        return recovered_ack or ack("20000", "0.010")

    async def modify_order(**kwargs):
        async with get_sessionmaker()() as other:
            event = await other.scalar(select(OrderEvent).where(OrderEvent.event_type == "AMEND_REQUEST"))
            assert event is not None
        calls.append("modify")
        if ambiguous:
            raise ExchangeTimeout("write timeout")
        if scenario == "filled_during_amend":
            return ack("20000", "0.010", status="FILLED", filled=D("0.010"))
        return ack("19500", "0.008")

    async def aclose():
        pass

    async def resolve(*args, **kwargs):
        assert kwargs["allow_operator_fallback"] is False
        return SimpleNamespace(query_order=query_order, modify_order=modify_order, aclose=aclose)

    async def rules(*args):
        return RULES

    async def risk(*args, **kwargs):
        assert kwargs["remaining"] == D("0.008")
        return SimpleNamespace(approved=scenario != "risk_refused", reason_codes=["STOP_NEW_TRADES"])

    monkeypatch.setattr(order_amendment, "resolve_live_client", resolve)
    monkeypatch.setattr(order_amendment, "_rules", rules)
    monkeypatch.setattr(order_amendment, "evaluate_amendment", risk)
    path = f"/api/v1/trading/orders/{order.id}/amend"
    payload = {"request_id": str(uuid.uuid4()), "price": "19500", "quantity": "0.008"}
    first = await client.post(path, headers=auth_headers, json=payload)
    assert first.status_code == 200
    if scenario == "risk_refused":
        assert first.json()["outcome"] == "REJECTED" and "modify" not in calls
        assert first.json()["reason_codes"] == ["STOP_NEW_TRADES"]
        return
    if ambiguous:
        assert first.json()["outcome"] == "PENDING"
        blocked = await client.post(path, headers=auth_headers, json=payload | {"request_id": str(uuid.uuid4())})
        assert blocked.status_code == 409
        if scenario == "timeout":
            recovered_ack = ack("19500", "0.008")
        else:
            worker = ExecutionEngine(SimpleNamespace(query_order=query_order), get_sessionmaker())
            previous_calls = len(calls)
            assert await worker.recover_pending(user_id=uuid.uuid4(), mode="TESTNET") == 0
            assert await worker.recover_pending(user_id=admin_user.id, mode="MAINNET") == 0
            assert await worker.recover_pending(user_id=admin_user.id, mode="TESTNET", owned_client=False) == 0
            assert len(calls) == previous_calls
            recovered_ack = ack("19500", "0.008", client_order_id="other-order")
            assert await worker.recover_pending(user_id=admin_user.id, mode="TESTNET") == 0
            if scenario == "restart_terminal":
                # An order stream may record the cancellation before the worker resumes.
                await db_session.refresh(order)
                order.status = "CANCELED"
                await db_session.commit()
                recovered_ack = ack("20000", "0.010", status="CANCELED", filled=D("0.004"))
            else:
                recovered_ack = ack("19500", "0.008", status="PARTIALLY_FILLED", filled=D("0.004"))
            assert await worker.recover_pending(user_id=admin_user.id, mode="TESTNET") == 1
            async with get_sessionmaker()() as check:
                stored = await check.get(Order, order.id)
                assert stored.filled_quantity == D("0.004")
                assert stored.quantity == recovered_ack.orig_qty
                assert stored.price == recovered_ack.price
                results = list(await check.scalars(select(OrderEvent).where(
                    OrderEvent.order_id == order.id, OrderEvent.event_type == "AMEND_RESULT",
                )))
                assert len(results) == 1 and results[0].payload["request_id"] == payload["request_id"]
            calls_before_replay = len(calls)
    replay = await client.post(path, headers=auth_headers, json=payload)
    assert replay.status_code == 200
    assert calls.count("modify") == 1
    if scenario.startswith("restart_"):
        assert len(calls) == calls_before_replay
    if scenario in {"filled_during_amend", "restart_terminal"}:
        assert replay.json()["outcome"] == "TERMINAL"
        assert replay.json()["order"]["status"] == ("FILLED" if scenario == "filled_during_amend" else "CANCELED")
    else:
        assert replay.json()["outcome"] == "APPLIED"
        assert D(replay.json()["order"]["price"]) == D("19500")


@pytest.mark.asyncio(loop_scope="session")
async def test_amend_preview_keeps_side_quantity_notional_and_owner_boundaries(
    client, auth_headers, admin_user, trader_user, login, db_session,
) -> None:
    from conftest import TRADER_PASSWORD, TRADER_USERNAME

    order = Order(
        user_id=admin_user.id, client_order_id="amend-preview", symbol="BTCUSDT",
        side="BUY", order_type="LIMIT", status="PARTIALLY_FILLED", mode="TESTNET",
        quantity=D("0.010"), filled_quantity=D("0.004"), price=D("20000"),
    )
    db_session.add(order)
    await db_session.commit()
    path = f"/api/v1/trading/orders/{order.id}/amend-preview"
    requested = {"quantity": "0.008", "price": "19500"}
    response = await client.post(path, json=requested, headers=auth_headers)
    assert response.status_code == 200
    assert D(response.json()["proposed_remaining_quantity"]) == D("0.004")
    for change in [
        {"quantity": "0.004"}, {"quantity": "0.011"}, {"price": "20001"},
    ]:
        response = await client.post(path, json=requested | change, headers=auth_headers)
        assert response.status_code == 409
    trader_headers = await login(TRADER_USERNAME, TRADER_PASSWORD)
    assert (await client.post(path, json=requested, headers=trader_headers)).status_code == 404
    await db_session.refresh(order)
    assert order.price == D("20000") and order.quantity == D("0.010")


def test_binance_modify_limit_uses_signed_put_and_never_replays_ambiguous_write() -> None:
    import httpx

    from aion.exchange.client import BinanceFuturesClient

    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        assert request.url.path == "/fapi/v1/order"
        assert request.headers["X-MBX-APIKEY"] == "test-key"
        assert request.url.params["signature"]
        assert request.url.params["orderId"] == "42"
        assert "origClientOrderId" not in request.url.params
        assert request.url.params["symbol"] == "BTCUSDT"
        assert request.url.params["side"] == "BUY"
        assert request.url.params["quantity"] == "0.009"
        assert request.url.params["price"] == "19800"
        if len(calls) == 1:
            return httpx.Response(200, json={"orderId": 42, "origQty": "0.009", "price": "19800", "status": "NEW"})
        return httpx.Response(503, json={"code": -1007, "msg": "execution status unknown"})

    async def scenario():
        client = BinanceFuturesClient("test-key", "test-secret", transport=httpx.MockTransport(handler))
        try:
            params = {"symbol": "BTCUSDT", "side": "BUY", "quantity": D("0.009"), "price": D("19800"),
                      "order_id": "42", "client_order_id": "local-42"}
            ack = await client.modify_order(**params)
            assert ack.order_id == "42" and ack.orig_qty == D("0.009")
            with pytest.raises(BinanceAPIError):
                await client.modify_order(**params)
            with pytest.raises(ValueError, match="finite"):
                await client.modify_order(**(params | {"price": D("NaN")}))
        finally:
            await client.aclose()

    run(scenario())
    assert calls == ["PUT", "PUT"]


def test_binance_cancel_never_replays_ambiguous_write() -> None:
    import httpx

    from aion.exchange.client import BinanceFuturesClient

    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        return httpx.Response(503, json={"code": -1007, "msg": "execution status unknown"})

    async def scenario() -> None:
        client = BinanceFuturesClient("test-key", "test-secret", transport=httpx.MockTransport(handler))
        try:
            with pytest.raises(BinanceAPIError):
                await client.cancel_order(symbol="BTCUSDT", order_id="42")
        finally:
            await client.aclose()

    run(scenario())
    assert calls == ["DELETE"]


def test_binance_algo_protection_preserves_ids_and_confirms_child_fill() -> None:
    import httpx

    from aion.exchange.client import BinanceFuturesClient

    calls = []
    actual_status = "NEW"
    ambiguous = False
    algo = {
        "algoId": 42, "clientAlgoId": "protect-42", "symbol": "BTCUSDT", "side": "SELL",
        "orderType": "STOP_MARKET", "algoStatus": "NEW", "positionSide": "BOTH",
        "triggerPrice": "19000", "closePosition": True, "quantity": "0",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        params = request.url.params
        calls.append((request.method, path))
        assert request.headers["X-MBX-APIKEY"] == "test-key" and params["signature"]
        if path == "/fapi/v1/algoOrder":
            if request.method == "POST":
                assert params["algoType"] == "CONDITIONAL" and params["clientAlgoId"] == "protect-42"
                assert params["triggerPrice"] == "19000" and params["closePosition"] == "true"
                assert "quantity" not in params and "reduceOnly" not in params and "stopPrice" not in params
                if ambiguous:
                    return httpx.Response(503, json={"code": "-1007", "msg": "execution status unknown"})
                return httpx.Response(200, json=algo)
            assert params.get("algoId") == "42" or params.get("clientAlgoId") == "protect-42"
            if request.method == "DELETE":
                return httpx.Response(200, json={"algoId": 42, "clientAlgoId": "protect-42", "code": "200"})
            return httpx.Response(200, json={**algo, "algoStatus": "FINISHED", "actualOrderId": "77"})
        if path == "/fapi/v1/openAlgoOrders":
            return httpx.Response(200, json=[algo])
        assert path == "/fapi/v1/order"
        if params["orderId"] == "77":
            return httpx.Response(200, json={
                "orderId": 77, "symbol": "BTCUSDT", "side": "SELL", "positionSide": "BOTH",
                "type": "MARKET", "status": actual_status,
                "executedQty": "0.01" if actual_status == "FILLED" else "0",
                "avgPrice": "18999" if actual_status == "FILLED" else "0",
            })
        assert params["orderId"] == "24" and request.method == "DELETE"
        return httpx.Response(200, json={"orderId": 24, "status": "CANCELED"})

    async def scenario() -> None:
        nonlocal actual_status, ambiguous
        client = BinanceFuturesClient("test-key", "test-secret", transport=httpx.MockTransport(handler))
        params = {
            "symbol": "BTCUSDT", "side": "SELL", "order_type": "STOP_MARKET", "close_position": True,
            "stop_price": D("19000"), "client_order_id": "protect-42", "position_side": "BOTH",
        }
        try:
            assert (await client.new_order(**params)).order_id == "algo:42"
            assert (await client.open_algo_orders("BTCUSDT"))[0].stop_price == D("19000")
            pending = await client.query_algo_order(symbol="BTCUSDT", client_order_id="protect-42")
            assert pending.status == "TRIGGERED" and pending.executed_qty == 0
            actual_status = "FILLED"
            filled = await client.query_order(symbol="BTCUSDT", order_id="algo:42")
            assert filled.order_id == "algo:42" and filled.actual_order_id == "77"
            assert filled.status == "FILLED" and filled.executed_qty == D("0.01") and filled.avg_price == D("18999")
            canceled = await client.cancel_order(symbol="BTCUSDT", order_id="algo:42")
            assert canceled.status == "CANCELED" and canceled.order_id == "algo:42"
            assert (await client.cancel_order(symbol="BTCUSDT", order_id="24")).order_id == "24"
            ambiguous = True
            with pytest.raises(BinanceAPIError):
                await client.new_order(**params)
        finally:
            await client.aclose()

    run(scenario())
    assert calls.count(("POST", "/fapi/v1/algoOrder")) == 2


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("case", ["wrong_position", "wrong_type", "wrong_trigger", "not_reducing", "missing"])
async def test_live_protection_requires_match_and_can_replace_missing_order(
    admin_user, db_session, monkeypatch, case,
) -> None:
    from aion.core.db import get_sessionmaker
    from aion.services.live_trading import ensure_protection

    position = LivePosition(
        id=uuid.uuid4(), user_id=admin_user.id, mode="TESTNET", symbol="BTCUSDT",
        position_side="LONG", quantity=D("0.01"), entry_price=D("20000"), stop_loss=D("19000"),
        sl_order_id="old-stop",
    )
    prefix = f"aion-sl-{position.id.hex[:20]}"
    db_session.add(position)
    db_session.add(Order(
        user_id=admin_user.id, client_order_id=prefix, exchange_order_id="old-stop", symbol="BTCUSDT",
        side="SELL", order_type="STOP_MARKET", purpose="PROTECTIVE", quantity=D("0"),
        status="CANCELED", mode="TESTNET",
    ))
    await db_session.commit()
    broker = FakeBroker()
    if case != "missing":
        broker.open_orders_result = [OrderAck(
            symbol="BTCUSDT", side="SELL", status="NEW", order_id="old-stop", client_order_id=prefix,
            order_type="TAKE_PROFIT_MARKET" if case == "wrong_type" else "STOP_MARKET",
            position_side="SHORT" if case == "wrong_position" else "LONG",
            stop_price=D("18000") if case == "wrong_trigger" else D("19000"),
            close_position=case != "not_reducing",
        )]

    async def place(**kwargs):
        assert case == "missing"
        assert kwargs["close_position"] is True
        assert kwargs["client_order_id"].startswith(prefix + "-") and len(kwargs["client_order_id"]) <= 36
        broker.new_order_calls += 1
        return OrderAck(
            symbol="BTCUSDT", side="SELL", status="NEW", order_type="STOP_MARKET",
            order_id="algo:321", client_order_id=kwargs["client_order_id"],
            position_side="LONG", stop_price=D("19000"), close_position=True,
        )

    monkeypatch.setattr(broker, "new_order", place)
    await ensure_protection(broker, get_sessionmaker(), position.id)
    await db_session.refresh(position)
    if case == "missing":
        assert position.protection_status == "ACTIVE" and position.sl_order_id == "algo:321"
        assert broker.new_order_calls == 1
        assert len(list(await db_session.scalars(select(Order)))) == 2
    else:
        assert position.protection_status == "MISSING" and position.sl_order_id == "old-stop"
        assert "参数不匹配" in position.last_error
        assert broker.new_order_calls == 0


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("exchange_status", ["NEW", "FILLED"])
async def test_managed_protection_recovers_request_after_worker_stops(
    trader_user, db_session, settings, monkeypatch, exchange_status,
):
    from aion.core.db import get_sessionmaker
    from aion.services import live_trading

    factory = get_sessionmaker()
    position = LivePosition(
        user_id=trader_user.id, mode="TESTNET", symbol="BTCUSDT", position_side="LONG",
        quantity=D("0.01"), entry_price=D("20000"), stop_loss=D("19000"),
    )
    db_session.add(position)
    await db_session.commit()
    position_id = position.id
    client_ids = []
    exchange_available = False

    async def place(**kwargs):
        client_ids.append(kwargs["client_order_id"])
        async with factory() as verify:
            prior = await verify.scalar(select(Order).where(Order.client_order_id == client_ids[0]))
            assert prior.status == "SUBMITTED"
            claim = await verify.scalar(select(OrderEvent).where(OrderEvent.order_id == prior.id))
            assert claim.payload == {"position_id": str(position_id), "label": "sl", "transport": "algo"}
        raise asyncio.CancelledError

    async def query(**kwargs):
        assert kwargs.get("client_order_id") == client_ids[0] or kwargs.get("order_id") == "algo:512"
        if not exchange_available:
            raise ExchangeTimeout("not confirmed")
        return OrderAck(
            symbol="BTCUSDT", side="SELL", status=exchange_status, order_type="STOP_MARKET",
            order_id="algo:512", client_order_id=client_ids[0], position_side="LONG",
            stop_price=D("19000"), close_position=True, avg_price=D("19000"),
            actual_order_id="513" if exchange_status == "FILLED" else None,
            executed_qty=D("0.01") if exchange_status == "FILLED" else D(0),
        )

    async def empty(**_):
        return []

    async def aclose():
        pass

    broker = SimpleNamespace(
        open_orders=empty, open_algo_orders=empty, positions=empty, user_trades=empty,
        new_order=place, query_order=query, query_algo_order=query, aclose=aclose,
    )

    async def resolve(*_, **__):
        return broker

    monkeypatch.setattr(live_trading, "resolve_live_client", resolve)
    with pytest.raises(asyncio.CancelledError):
        await live_trading.ensure_protection(broker, factory, position_id)
    await live_trading.ensure_protection(broker, factory, position_id)
    await db_session.refresh(position)
    assert position.protection_status == "UNKNOWN" and position.sl_order_id is None
    assert len(client_ids) == 1
    exchange_available = True
    if exchange_status == "FILLED":
        assert await live_trading.close_live_position(factory, settings, position_id)
    else:
        await live_trading.ensure_protection(broker, factory, position_id)
        # REST listing can lag. Query the stored order before replacing it.
        await live_trading.ensure_protection(broker, factory, position_id)
    await db_session.refresh(position)
    orders = list(await db_session.scalars(select(Order).where(Order.user_id == trader_user.id)))
    assert len(client_ids) == len(orders) == 1
    assert orders[0].status == ("ACKNOWLEDGED" if exchange_status == "NEW" else "FILLED")
    assert position.sl_order_id == orders[0].exchange_order_id == "algo:512"
    assert position.protection_status == ("ACTIVE" if exchange_status == "NEW" else "CLOSED")
    if exchange_status == "FILLED":
        assert position.exit_order_id == orders[0].id
        fill = await db_session.scalar(select(Fill).where(Fill.order_id == orders[0].id))
        assert fill.quantity == D("0.01") and fill.price == D("19000")


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("result", ["filled", "partial", "unconfirmed", "opposite_side", "no_fill_evidence"])
async def test_close_api_keeps_protection_unless_exit_is_confirmed(
    client, auth_headers, admin_user, db_session, monkeypatch, result,
) -> None:
    from aion.services import live_trading

    broker = FakeBroker()
    operations = []

    async def positions(**kwargs):
        if result == "no_fill_evidence":
            return []
        quantity = D("-0.02") if result == "opposite_side" else D("0.02")
        return [SimpleNamespace(symbol="BTCUSDT", position_side="BOTH", quantity=quantity,
                                abs_quantity=abs(quantity))]

    async def new_order(**kwargs):
        operations.append("submit")
        assert kwargs["quantity"] == D("0.01")
        assert kwargs["reduce_only"] is True and kwargs["side"] == "SELL"
        return OrderAck(
            symbol="BTCUSDT", side="SELL", order_type="MARKET",
            client_order_id=kwargs["client_order_id"], order_id="exit-1",
            status={"filled": "FILLED", "partial": "PARTIALLY_FILLED"}.get(result, "NEW"),
            avg_price=D("20010") if result in {"filled", "partial"} else D("0"),
            executed_qty={"filled": D("0.01"), "partial": D("0.004")}.get(result, D("0")),
        )

    finish_partial = False

    async def query_order(**kwargs):
        if result == "partial" and kwargs.get("order_id") == "exit-1":
            return OrderAck(
                symbol="BTCUSDT", side="SELL", order_type="MARKET", order_id="exit-1",
                status="FILLED" if finish_partial else "PARTIALLY_FILLED",
                avg_price=D("20016") if finish_partial else D("20010"),
                executed_qty=D("0.010") if finish_partial else D("0.004"),
            )
        return broker._default_ack()

    async def cancel_order(**kwargs):
        operations.append(kwargs["order_id"])
        return broker._default_ack("CANCELED")

    async def no_trades(**kwargs):
        return []

    async def aclose():
        pass

    async def resolve(*args, **kwargs):
        return broker

    for name, implementation in [
        ("positions", positions), ("new_order", new_order), ("cancel_order", cancel_order),
        ("query_order", query_order), ("user_trades", no_trades), ("aclose", aclose),
    ]:
        monkeypatch.setattr(broker, name, implementation, raising=False)
    monkeypatch.setattr(live_trading, "resolve_live_client", resolve)
    position = LivePosition(
        id=uuid.uuid4(),
        user_id=admin_user.id, mode="TESTNET", symbol="BTCUSDT", position_side="LONG",
        quantity=D("0.01"), entry_price=D("20000"), protection_status="ACTIVE",
        stop_loss=D("19000") if result == "partial" else None,
        sl_order_id="stop-1", tp_order_id="take-1",
    )
    if result == "partial":
        broker.open_orders_result = [OrderAck(
            symbol="BTCUSDT", side="SELL", order_type="STOP_MARKET", order_id="stop-1",
            client_order_id=f"aion-sl-{position.id.hex[:20]}", status="NEW",
            position_side="LONG", stop_price=D("19000"), close_position=True,
        )]
    db_session.add(position)
    await db_session.commit()
    response = await client.post(
        f"/api/v1/autopilot/positions/{position.id}/close", headers=auth_headers,
    )
    await db_session.refresh(position)
    outcomes = list(await db_session.scalars(select(TradeOutcome)))
    if result == "filled":
        assert response.status_code == 200 and response.json()["closed"] is True
        assert operations == ["submit", "stop-1", "take-1"]
        assert position.status == "CLOSED"
        assert len(outcomes) == 1 and outcomes[0].exit_price == D("20010")
    elif result == "partial":
        assert response.status_code == 503 and operations == ["submit"]
        assert position.status == "OPEN" and position.quantity == D("0.006")
        assert position.sl_order_id == "stop-1"
        exit_order = await db_session.scalar(select(Order).where(Order.exchange_order_id == "exit-1"))
        assert exit_order.status == "PARTIALLY_FILLED"
        assert exit_order.quantity == D("0.01") and exit_order.filled_quantity == D("0.004")
        assert outcomes == []
        url = f"/api/v1/autopilot/positions/{position.id}/close"
        assert (await client.post(url, headers=auth_headers)).status_code == 503
        await db_session.refresh(position)
        assert position.quantity == D("0.006") and operations == ["submit"]
        finish_partial = True
        assert (await client.post(url, headers=auth_headers)).status_code == 200
        await db_session.refresh(position)
        assert position.status == "CLOSED" and operations == ["submit", "stop-1", "take-1"]
        fills = list(await db_session.scalars(select(Fill).where(Fill.order_id == exit_order.id)
                                            .order_by(Fill.traded_at)))
        assert [(fill.quantity, fill.price) for fill in fills] == [
            (D("0.004"), D("20010")), (D("0.006"), D("20020")),
        ]
    else:
        assert response.status_code == 503
        assert operations == (["submit"] if result == "unconfirmed" else [])
        assert position.status == "OPEN" and position.protection_status == "ACTIVE"
        assert outcomes == []


@pytest.mark.asyncio(loop_scope="session")
async def test_account_sync_recovers_exit_after_process_stops(settings, trader_user, db_session, monkeypatch):
    from aion.core.db import get_sessionmaker
    from aion.models.base import utcnow
    from aion.services import live_trading

    factory = get_sessionmaker()
    position = LivePosition(
        user_id=trader_user.id, mode="TESTNET", symbol="BTCUSDT", position_side="LONG",
        quantity=D("0.01"), entry_price=D("20000"), sl_order_id="original-stop",
    )
    db_session.add(position)
    await db_session.commit()
    position_id = position.id
    sent = []
    canceled = []

    async def positions(**kwargs):
        if sent:
            return []
        return [SimpleNamespace(symbol="BTCUSDT", position_side="BOTH", quantity=D("0.01"), abs_quantity=D("0.01"))]

    async def submit(**kwargs):
        sent.append(kwargs["client_order_id"])
        async with factory() as verify:
            persisted = await verify.get(LivePosition, position_id)
            order = await verify.get(Order, persisted.exit_order_id)
            assert order.client_order_id == sent[-1] and order.status == "SUBMITTED"
        raise asyncio.CancelledError

    async def query(**kwargs):
        assert kwargs["client_order_id"] == sent[0]
        return OrderAck(
            symbol="BTCUSDT", side="SELL", order_type="MARKET", client_order_id=sent[0],
            order_id="filled-exit", status="FILLED", orig_qty=D("0.01"),
            executed_qty=D("0.01"), avg_price=D("20010"),
        )

    async def cancel(**kwargs):
        canceled.append(kwargs["order_id"])

    async def account_info():
        return SimpleNamespace(
            total_margin_balance=D("100"), total_wallet_balance=D("100"), total_unrealized_pnl=D(0),
            available_balance=D("100"), total_initial_margin=D(0), total_maint_margin=D(0), can_trade=True,
        )

    async def empty(**kwargs):
        return []

    async def close():
        pass

    async def resolve(*args, **kwargs):
        return SimpleNamespace(
            positions=positions, new_order=submit, query_order=query, cancel_order=cancel,
            account_info=account_info, open_orders=empty, open_algo_orders=empty, user_trades=empty, aclose=close,
        )

    monkeypatch.setattr(live_trading, "resolve_live_client", resolve)
    with pytest.raises(asyncio.CancelledError):
        await live_trading.close_live_position(factory, settings, position_id)
    update = SimpleNamespace(
        client_order_id=sent[0], order_id="filled-exit", status="FILLED", cum_filled_qty=D("0.01"),
        avg_price=D("20010"), execution_type="TRADE", trade_id="verified", last_filled_qty=D("0.01"),
        last_price=D("20010"), trade_time=utcnow(), symbol="BTCUSDT", commission=D(0),
        realized_pnl=D("0.1"), commission_asset="USDT", is_maker=False,
    )
    async with factory() as streamed:
        assert await live_trading._apply_order_update(streamed, trader_user.id, "TESTNET", update)
        assert not list(await streamed.scalars(select(Fill)))

    await live_trading._sync_user_mode(factory, settings, trader_user.id, "TESTNET")
    await live_trading._sync_user_mode(factory, settings, trader_user.id, "TESTNET")
    await db_session.refresh(position)
    fills = list(await db_session.scalars(select(Fill).where(Fill.order_id == position.exit_order_id)))
    outcomes = list(await db_session.scalars(select(TradeOutcome).where(TradeOutcome.user_id == trader_user.id)))
    assert position.status == "CLOSED" and len(sent) == 1 and canceled == ["original-stop"]
    assert len(fills) == len(outcomes) == 1 and fills[0].quantity == D("0.01")
    assert outcomes[0].exit_reason == "MANUAL" and outcomes[0].exit_price == D("20010")


@pytest.mark.asyncio(loop_scope="session")
async def test_open_order_tool_limits_account_mode_and_unresolved_status(
    client, auth_headers, admin_user, trader_user, db_session
) -> None:
    rows = [
        ("uncertain", admin_user.id, "TESTNET", "UNKNOWN"),
        ("partial", admin_user.id, "TESTNET", "PARTIALLY_FILLED"),
        ("terminal", admin_user.id, "TESTNET", "CANCELED"),
        ("another_mode", admin_user.id, "MAINNET", "ACKNOWLEDGED"),
        ("another_account", trader_user.id, "TESTNET", "ACKNOWLEDGED"),
        ("not_sent", admin_user.id, "TESTNET", "CREATED"),
    ]
    for name, user_id, mode, state in rows:
        db_session.add(Order(
            user_id=user_id, client_order_id=name, symbol="BTCUSDT",
            side="BUY", order_type="LIMIT", quantity=D("0.01"), mode=mode, status=state,
        ))
    await db_session.commit()

    url = "/api/v1/trading/orders?open_only=true&mode=TESTNET&symbol=btcusdt&limit=1"
    seen = set()
    for offset in range(2):
        response = await client.get(f"{url}&offset={offset}", headers=auth_headers)
        assert response.status_code == 200
        body = response.json()
        assert body["total"] == 2
        seen.update(row["status"] for row in body["items"])
    assert seen == {"UNKNOWN", "PARTIALLY_FILLED"}
    missing_mode = await client.get("/api/v1/trading/orders?open_only=true", headers=auth_headers)
    assert missing_mode.status_code == 422


@pytest.mark.asyncio(loop_scope="session")
async def test_order_status_tool_returns_only_owned_ledger_evidence(
    client, auth_headers, db_session, trader_user, login
) -> None:
    from conftest import TRADER_PASSWORD, TRADER_USERNAME

    from aion.core.errors import AppError, ErrorCode
    from aion.services.trading_tools import get_order_status

    order = Order(
        user_id=trader_user.id, client_order_id="query-partial", symbol="BTCUSDT",
        side="BUY", order_type="LIMIT", status="UNKNOWN", mode="TESTNET",
        quantity=D("0.01"), filled_quantity=D("0.004"),
    )
    db_session.add(order)
    await db_session.flush()
    db_session.add(OrderEvent(order_id=order.id, event_type="UNKNOWN_OUTCOME", to_status="UNKNOWN"))
    db_session.add(Fill(
        order_id=order.id, exchange_trade_id="query-fill", symbol=order.symbol,
        side=order.side, price=D("20000"), quantity=D("0.004"), quote_quantity=D("80"), traded_at=NOW,
    ))
    await db_session.commit()
    with pytest.raises(AppError) as exc:
        await get_order_status(db_session, user_id=uuid.uuid4(), order_id=order.id)
    assert exc.value.code == ErrorCode.NOT_FOUND

    path = f"/api/v1/trading/orders/{order.id}"
    trader_headers = await login(TRADER_USERNAME, TRADER_PASSWORD)
    for headers in (trader_headers, auth_headers):
        response = await client.get(path, headers=headers)
        assert response.status_code == 200
        detail = response.json()
        assert detail["status"] == "UNKNOWN"
        assert D(detail["filled_quantity"]) == D("0.004")
        assert [event["to_status"] for event in detail["events"]] == ["UNKNOWN"]
        assert [fill["exchange_trade_id"] for fill in detail["fills"]] == ["query-fill"]

    fills_url = "/api/v1/trading/fills"
    scoped = f"{fills_url}?mode=TESTNET&symbol=btcusdt&order_id={order.id}"
    results = (
        (scoped, trader_headers, ["query-fill"]),
        (scoped, auth_headers, []),
        (f"{fills_url}?mode=MAINNET", trader_headers, []),
        (fills_url, auth_headers, ["query-fill"]),
        (f"{scoped}&offset=1", trader_headers, []),
    )
    for endpoint, headers, expected in results:
        response = await client.get(endpoint, headers=headers)
        assert response.status_code == 200
        assert [fill["exchange_trade_id"] for fill in response.json()["items"]] == expected
    invalid = await client.get(f"{fills_url}?mode=OTHER", headers=trader_headers)
    assert invalid.status_code == 422


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("issue", ["another_account", "another_mode", "wrong_symbol", "expired", "rejected"])
async def test_place_tool_refuses_mismatched_authorization(
    db_session, admin_user, settings, monkeypatch, issue
) -> None:
    from aion.core.db import get_sessionmaker
    from aion.models.base import utcnow
    from aion.services import trading_tools

    intent = make_intent(
        user_id=admin_user.id, status="APPROVED",
        expires_at=utcnow() + dt.timedelta(minutes=-1 if issue == "expired" else 1),
    )
    db_session.add(intent)
    await db_session.flush()
    decision = RiskDecision(
        intent_id=intent.id, user_id=admin_user.id,
        symbol="ETHUSDT" if issue == "wrong_symbol" else intent.symbol,
        mode="MAINNET" if issue == "another_mode" else intent.mode,
        approved=issue != "rejected",
    )
    db_session.add(decision)
    await db_session.commit()

    async def execute(*args, **kwargs):
        pytest.fail("An unauthorized intent reached the execution service")

    monkeypatch.setattr(trading_tools, "execute_live_entry", execute)
    with pytest.raises(PermissionError, match="matching approved"):
        await trading_tools.place_order(
            get_sessionmaker(), settings,
            user_id=uuid.uuid4() if issue == "another_account" else admin_user.id,
            mode=intent.mode, intent_id=intent.id, decision_id=decision.id,
        )


@pytest.mark.asyncio(loop_scope="session")
async def test_cancel_tool_refuses_protection_and_another_account(
    db_session, admin_user, settings, monkeypatch
) -> None:
    from aion.core.errors import AppError, ErrorCode
    from aion.services import trading_tools

    order = Order(
        user_id=admin_user.id, client_order_id="protected-entry", symbol="BTCUSDT",
        side="SELL", order_type="STOP_MARKET", purpose="PROTECTIVE",
        status="ACKNOWLEDGED", quantity=D("0.01"), mode="TESTNET",
    )
    db_session.add(order)
    await db_session.commit()

    async def resolve_client(*args, **kwargs):
        pytest.fail("An unauthorized cancel reached the Binance client")

    monkeypatch.setattr(trading_tools, "resolve_live_client", resolve_client)
    for user_id, code in [(uuid.uuid4(), ErrorCode.NOT_FOUND), (admin_user.id, ErrorCode.CONFLICT)]:
        with pytest.raises(AppError) as exc:
            await trading_tools.cancel_order(db_session, settings, user_id=user_id, order_id=order.id)
        assert exc.value.code == code


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("exchange_status", ["FILLED", "CANCELED", None])
async def test_cancel_api_reports_and_persists_exchange_outcome(
    client, auth_headers, admin_user, db_session, monkeypatch, exchange_status
) -> None:
    from aion.services import trading_tools

    broker = FakeBroker()
    broker.cancel_error = ExchangeTimeout("cancel timeout")
    if exchange_status is None:
        broker.query_error = ExchangeTimeout("lookup timeout")
    else:
        broker.query_ack = OrderAck(
            symbol="BTCUSDT",
            status=exchange_status,
            side="BUY",
            order_type="LIMIT",
            executed_qty=D("0.01") if exchange_status == "FILLED" else D("0.004"),
        )

    async def resolve_client(*args, **kwargs):
        return broker

    async def close_client() -> None:
        pass

    monkeypatch.setattr(broker, "aclose", close_client, raising=False)
    monkeypatch.setattr(trading_tools, "resolve_live_client", resolve_client)
    order = Order(
        user_id=admin_user.id,
        client_order_id="api-cancel-entry",
        exchange_order_id="9001",
        symbol="BTCUSDT",
        side="BUY",
        position_side="LONG",
        order_type="LIMIT",
        status="ACKNOWLEDGED",
        quantity=D("0.01"),
        mode="TESTNET",
    )
    db_session.add(order)
    await db_session.commit()
    path = f"/api/v1/trading/orders/{order.id}/cancel"

    first = await client.post(path, json={}, headers=auth_headers)
    replay = await client.post(path, json={}, headers=auth_headers)

    expected = exchange_status or "UNKNOWN"
    assert first.status_code == replay.status_code == 202
    actual, repeated = first.json(), replay.json()
    for field in ("filled_quantity", "remaining_quantity"):
        assert D(actual.pop(field)) == D(repeated.pop(field))
    assert actual == repeated
    assert actual["status"] == expected
    assert actual["canceled"] is (expected == "CANCELED")
    assert D(first.json()["remaining_quantity"]) == (
        D("0") if expected == "FILLED" else D("0.006") if expected == "CANCELED" else D("0.01")
    )
    assert broker.cancel_calls == 1
    assert broker.query_calls == (2 if expected == "UNKNOWN" else 1)
    await db_session.refresh(order)
    assert order.status == expected
    assert (order.terminal_at is None) is (expected == "UNKNOWN")
    events = (await db_session.scalars(
        select(OrderEvent).where(OrderEvent.order_id == order.id)
    )).all()
    assert sum(event.event_type == "CANCEL_REQUEST" for event in events) == 1
    assert any(event.to_status == expected for event in events)


def test_timeout_over_http_is_one_post_and_one_get() -> None:
    httpx = pytest.importorskip("httpx")
    calls: list[tuple[str, str]] = []

    def handler(request: Any) -> Any:
        calls.append((request.method, request.url.path))
        if request.method == "POST":
            raise httpx.TimeoutException("simulated timeout", request=request)
        return httpx.Response(
            200,
            json={
                "symbol": "BTCUSDT",
                "status": "FILLED",
                "side": "BUY",
                "type": "MARKET",
                "orderId": 4242,
                "clientOrderId": request.url.params.get("origClientOrderId"),
                "origQty": "0.01",
                "executedQty": "0.01",
                "avgPrice": "20000",
                "price": "0",
                "updateTime": 1700000000000,
            },
        )

    session = FakeSession()

    async def scenario() -> Order:
        from aion.exchange.client import BinanceFuturesClient

        client = BinanceFuturesClient(
            "test-key",
            "test-secret",
            transport=httpx.MockTransport(handler),
        )
        try:
            engine = ExecutionEngine(client, lambda: session)
            return await engine.submit(make_intent(), make_decision(), RULES)
        finally:
            await client.aclose()

    order = run(scenario())

    assert order.status == "FILLED"
    order_calls = [method for method, path in calls if path == "/fapi/v1/order"]
    assert order_calls == ["POST", "GET"]
    assert len(calls) == 2


@pytest.mark.asyncio(loop_scope="session")
async def test_restarted_worker_recovers_committed_submission_without_resending(trader_user):
    from sqlalchemy import select

    from aion.core.db import get_sessionmaker

    factory = get_sessionmaker()
    async with factory() as db:
        intent = make_intent(user_id=trader_user.id)
        db.add(intent)
        await db.commit()

    class InterruptedBroker(FakeBroker):
        async def new_order(self, **params: Any) -> OrderAck:
            # The local row must already be visible to a different connection.
            async with factory() as db:
                row = await db.scalar(select(Order).where(Order.client_order_id == params["client_order_id"]))
                assert row is not None and row.status == "SUBMITTED"
                assert row.user_id == trader_user.id
            self.new_order_calls += 1
            raise asyncio.CancelledError

    broker = InterruptedBroker()
    decision = make_decision()
    with pytest.raises(asyncio.CancelledError):
        await ExecutionEngine(broker, factory).submit(intent, decision, RULES)

    broker.query_ack = broker._default_ack("FILLED")
    resumed = ExecutionEngine(broker, factory)
    assert await resumed.recover_pending(user_id=uuid.uuid4(), mode="TESTNET") == 0
    assert await resumed.recover_pending(user_id=trader_user.id, mode="MAINNET") == 0
    assert await resumed.recover_pending(user_id=trader_user.id, mode="TESTNET") == 1
    result = await resumed.submit(intent, decision, RULES)
    assert result.status == "FILLED"
    assert broker.new_order_calls == 1
    assert broker.query_calls == 1


@pytest.mark.asyncio(loop_scope="session")
async def test_live_entry_rechecks_venue_isolation_after_exchange_reads(db_session, admin_user, settings, monkeypatch):
    from unittest.mock import AsyncMock

    from aion.core.db import get_sessionmaker
    from aion.exchange.venue import set_shared_venue_isolation
    from aion.models.base import utcnow
    from aion.services import live_trading

    factory = get_sessionmaker()
    intent = make_intent(
        user_id=admin_user.id, status="APPROVED", expires_at=utcnow() + dt.timedelta(minutes=1),
    )
    db_session.add(intent)
    db_session.add(AutopilotConfig(
        user_id=admin_user.id, enabled=True, auto_execute=True, execution_mode="TESTNET",
        live_authorized_at=utcnow(), symbols=["BTCUSDT"],
    ))
    await db_session.flush()
    decision = make_decision()
    decision.user_id = admin_user.id
    decision.intent_id = intent.id
    db_session.add(decision)
    await db_session.commit()

    async def mark_price(_symbol):
        async with factory() as db:
            await set_shared_venue_isolation(db, "binance_usdm", isolated=True, reason="TEST_DRILL")
            await db.commit()
        return SimpleNamespace(mark_price=D("100"))

    exchange = AsyncMock()
    exchange.mark_price.side_effect = mark_price
    monkeypatch.setattr(live_trading, "resolve_live_client", AsyncMock(return_value=exchange))
    monkeypatch.setattr(live_trading, "_rules", AsyncMock(return_value=RULES))
    with pytest.raises(PermissionError, match="VENUE_ISOLATED"):
        await live_trading.execute_live_entry(
            factory, settings, user_id=admin_user.id, intent=intent, decision=decision, mode="TESTNET",
        )
    exchange.new_order.assert_not_awaited()
