"""Execute an owned, risk-checked limit amendment at most once per request."""

from __future__ import annotations

import uuid
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from aion.core.config import Settings
from aion.core.db import get_sessionmaker
from aion.core.errors import AppError, ErrorCode
from aion.exchange.client import BinanceFuturesClient
from aion.exchange.errors import BinanceAPIError, ExchangeNetworkError, ExchangeTimeout
from aion.exchange.orders import OrderAck
from aion.exchange.symbols import SymbolRuleError
from aion.execution.engine import ExecutionEngine
from aion.execution.state import TERMINAL_STATES, OrderState, from_exchange_status
from aion.models.autopilot import AutopilotConfig
from aion.models.trading import Order, OrderEvent, TradeIntent
from aion.risk.service import evaluate_amendment
from aion.schemas.trading import AmendOrderResult, ExecuteAmendOrderRequest, OrderOut
from aion.services.live_trading import _rules, resolve_live_client
from aion.services.trading_tools import preview_order_amendment


async def _event(
    db: AsyncSession, order: Order, kind: str, request_id: uuid.UUID | None = None,
) -> OrderEvent | None:
    stmt = select(OrderEvent).where(OrderEvent.order_id == order.id, OrderEvent.event_type == kind)
    if request_id is not None:
        stmt = stmt.where(OrderEvent.payload["request_id"].as_string() == str(request_id))
    return await db.scalar(stmt.order_by(OrderEvent.created_at.desc(), OrderEvent.id.desc()).limit(1))


def _result(order: Order, request_id: uuid.UUID, outcome: str, reasons: list[str] | None = None) -> AmendOrderResult:
    return AmendOrderResult(
        request_id=request_id, outcome=outcome, order=OrderOut.model_validate(order),
        reason_codes=reasons or [],
    )


async def _finish(
    db: AsyncSession, order: Order, request_id: uuid.UUID, outcome: str, reasons: list[str] | None = None,
) -> AmendOrderResult:
    db.add(OrderEvent(
        order_id=order.id, event_type="AMEND_RESULT", to_status=order.status,
        payload={"request_id": str(request_id), "outcome": outcome, "reason_codes": reasons or []},
    ))
    await db.commit()
    return _result(order, request_id, outcome, reasons)


async def _query(client: BinanceFuturesClient, order: Order) -> OrderAck:
    return await client.query_order(
        symbol=order.symbol, order_id=order.exchange_order_id,
        client_order_id=None if order.exchange_order_id else order.client_order_id,
    )


def _same_order(order: Order, ack: OrderAck) -> bool:
    return (
        ack.symbol == order.symbol and ack.side == order.side and ack.order_type == "LIMIT"
        and (
            ack.order_id == order.exchange_order_id if order.exchange_order_id
            else ack.client_order_id == order.client_order_id
        )
    )


async def _check_preflight(
    db: AsyncSession, settings: Settings, client: BinanceFuturesClient,
    order: Order, payload: ExecuteAmendOrderRequest,
) -> list[str]:
    config = await db.get(AutopilotConfig, order.user_id)
    if (
        config is None or not config.enabled or not config.auto_execute
        or config.execution_mode != order.mode or config.live_authorized_at is None
    ):
        return ["LIVE_AUTHORIZATION_REQUIRED"]
    if order.mode == "MAINNET" and not settings.mainnet_enabled:
        return ["MAINNET_DISABLED"]
    original = await db.get(TradeIntent, order.intent_id) if order.intent_id else None
    if (
        original is None or original.user_id != order.user_id or original.mode != order.mode
        or original.symbol != order.symbol or original.side != order.side
        or original.position_side != order.position_side or original.intent_type != "ENTRY"
    ):
        return ["ORIGINAL_INTENT_UNAVAILABLE"]
    if original.stop_loss is not None and (
        (order.side == "BUY" and payload.price <= original.stop_loss)
        or (order.side == "SELL" and payload.price >= original.stop_loss)
    ):
        return ["PROTECTIVE_TRIGGER_CONFLICT"]
    ack = await _query(client, order)
    if (
        not _same_order(order, ack) or ack.orig_qty != order.quantity or ack.price != order.price
        or from_exchange_status(ack.status) not in {OrderState.ACKNOWLEDGED, OrderState.PARTIALLY_FILLED}
        or payload.quantity <= max(ack.executed_qty, order.filled_quantity)
    ):
        return ["ORDER_CHANGED_RECONCILE_FIRST"]
    rules = await _rules(client, order.symbol)
    if rules.quantize_price(payload.price) != payload.price or rules.quantize_qty(payload.quantity) != payload.quantity:
        return ["INVALID_TICK_OR_STEP"]
    try:
        rules.check_order(payload.price, payload.quantity, "LIMIT")
    except SymbolRuleError:
        return ["INVALID_ORDER_SIZE"]
    risk = await evaluate_amendment(
        db, settings, original, price=payload.price, remaining=payload.quantity - ack.executed_qty,
    )
    return [] if risk.approved else [str(code) for code in risk.reason_codes]


async def amend_order(
    db: AsyncSession, settings: Settings, *, user_id: uuid.UUID, order_id: uuid.UUID,
    payload: ExecuteAmendOrderRequest,
) -> AmendOrderResult:
    order = await db.get(Order, order_id, with_for_update=True)
    if order is None or order.user_id != user_id:
        raise AppError(ErrorCode.NOT_FOUND, "Order not found.")
    request_id = payload.request_id
    claim = await _event(db, order, "AMEND_REQUEST", request_id)
    if claim is not None:
        if Decimal(claim.payload["price"]) != payload.price or Decimal(claim.payload["quantity"]) != payload.quantity:
            raise AppError(ErrorCode.CONFLICT, "Request ID already used for another amendment.")
        final = await _event(db, order, "AMEND_RESULT", request_id)
        if final is not None:
            return _result(order, request_id, final.payload["outcome"], final.payload["reason_codes"])

    if claim is None:
        previous = await _event(db, order, "AMEND_REQUEST")
        if previous is not None and await _event(db, order, "AMEND_RESULT", uuid.UUID(previous.payload["request_id"])) is None:
            raise AppError(ErrorCode.CONFLICT, "Recheck the pending amendment using its original request ID.")
        await preview_order_amendment(
            db, user_id=user_id, order_id=order_id, price=payload.price, quantity=payload.quantity,
        )
        if payload.price == order.price and payload.quantity == order.quantity:
            raise AppError(ErrorCode.CONFLICT, "Amendment must change price or quantity.")

    client = await resolve_live_client(db, settings, user_id, order.mode, allow_operator_fallback=False)
    if client is None:
        return _result(order, request_id, "PENDING" if claim else "REJECTED", ["EXCHANGE_ACCOUNT_UNAVAILABLE"])
    try:
        ack = None
        if claim is None:
            try:
                reasons = await _check_preflight(db, settings, client, order, payload)
            except (BinanceAPIError, ExchangeNetworkError, ExchangeTimeout):
                return _result(order, request_id, "REJECTED", ["EXCHANGE_PREFLIGHT_UNAVAILABLE"])
            if reasons:
                return _result(order, request_id, "REJECTED", reasons)
            db.add(OrderEvent(
                order_id=order.id, event_type="AMEND_REQUEST", from_status=order.status,
                payload={
                    "request_id": str(request_id), "price": str(payload.price), "quantity": str(payload.quantity),
                    "intent_id": str(order.intent_id),
                },
            ))
            prior_terms = (order.price, order.quantity, order.filled_quantity)
            await db.commit()
            await db.refresh(order, with_for_update=True)
            if order.status in TERMINAL_STATES:
                return await _finish(db, order, request_id, "TERMINAL")
            if (
                order.status not in {OrderState.ACKNOWLEDGED, OrderState.PARTIALLY_FILLED}
                or prior_terms != (order.price, order.quantity, order.filled_quantity)
            ):
                return await _finish(db, order, request_id, "REJECTED", ["ORDER_CHANGED_RECONCILE_FIRST"])
            try:
                ack = await client.modify_order(
                    symbol=order.symbol, side=order.side, quantity=payload.quantity, price=payload.price,
                    order_id=order.exchange_order_id,
                    client_order_id=None if order.exchange_order_id else order.client_order_id,
                )
            except BinanceAPIError as exc:
                if not exc.retryable:
                    return await _finish(db, order, request_id, "REJECTED", [f"EXCHANGE_{exc.code}"])
            except (ExchangeNetworkError, ExchangeTimeout):
                pass

        if ack is None or not _same_order(order, ack):
            try:
                ack = await _query(client, order)
            except (BinanceAPIError, ExchangeNetworkError, ExchangeTimeout):
                return _result(order, request_id, "PENDING", ["EXCHANGE_OUTCOME_UNCONFIRMED"])
        if _same_order(order, ack):
            status = from_exchange_status(ack.status)
            terminal = status in TERMINAL_STATES
            applied = (
                status in {OrderState.ACKNOWLEDGED, OrderState.PARTIALLY_FILLED}
                and ack.price == payload.price and ack.orig_qty == payload.quantity
            )
            if terminal or applied:
                await ExecutionEngine(client, get_sessionmaker()).apply_amendment_ack(db, order, ack)
                return await _finish(db, order, request_id, "TERMINAL" if terminal else "APPLIED")
        return _result(order, request_id, "PENDING", ["EXCHANGE_OUTCOME_UNCONFIRMED"])
    finally:
        await client.aclose()
