"""Execute an owned, risk-checked limit amendment at most once per request."""

from __future__ import annotations

import uuid
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aion.core.config import Settings
from aion.core.db import get_sessionmaker
from aion.core.errors import AppError, ErrorCode
from aion.exchange.client import BinanceFuturesClient
from aion.exchange.errors import BinanceAPIError, ExchangeNetworkError, ExchangeTimeout
from aion.exchange.symbols import SymbolRuleError
from aion.execution.engine import ExecutionEngine, record_amendment_result
from aion.execution.state import TERMINAL_STATES, OrderState, from_exchange_status
from aion.models.agent import AgentRun
from aion.models.autopilot import AutopilotConfig
from aion.models.trading import Order, OrderEvent, TradeIntent
from aion.risk.service import evaluate_amendment
from aion.schemas.trading import (
    AgentAmendResult,
    AgentOrderOut,
    AmendOrderAction,
    AmendOrderResult,
    ExecuteAmendOrderRequest,
    OrderOut,
)
from aion.services.live_trading import _rules, agent_mutation_block, resolve_live_client
from aion.services.trading_tools import (
    agent_entry_orders,
    pending_agent_cancel,
    preview_order_amendment,
)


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
    record_amendment_result(db, order, str(request_id), outcome, reasons)
    await db.commit()
    return _result(order, request_id, outcome, reasons)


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
    ack = await client.query_order(
        symbol=order.symbol, order_id=order.exchange_order_id,
        client_order_id=None if order.exchange_order_id else order.client_order_id,
    )
    if (
        not ExecutionEngine.matches_limit_order(order, ack) or ack.orig_qty != order.quantity or ack.price != order.price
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
    if not risk.approved:
        return [str(code) for code in risk.reason_codes]
    from aion.services.strategy_budgets import entry_strategy_rejection

    # Only an increase needs fresh capacity. The unresolved request is
    # committed under the same plan lock before it is sent to the exchange.
    remaining = payload.quantity - ack.executed_qty
    old_remaining = order.quantity - ack.executed_qty
    if remaining * payload.price <= old_remaining * order.price:
        return []
    strategy_rejection = await entry_strategy_rejection(
        db, original, remaining * payload.price, replacing_order_id=order.id,
    )
    return [strategy_rejection] if strategy_rejection else []


async def amend_order(
    db: AsyncSession, settings: Settings, *, user_id: uuid.UUID, order_id: uuid.UUID,
    payload: ExecuteAmendOrderRequest, agent_run_id: uuid.UUID | None = None,
) -> AmendOrderResult:
    run = None
    if agent_run_id is None:
        order = await db.get(Order, order_id, with_for_update=True)
    else:
        run = await db.get(AgentRun, agent_run_id)
        if run is None or run.user_id != user_id or run.trigger != "autopilot":
            raise AppError(ErrorCode.NOT_FOUND, "Agent run not found.")
        order = await db.scalar(
            agent_entry_orders(user_id, run.mode, run.symbol).where(Order.id == order_id).with_for_update(of=Order)
        )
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

    if run is not None:
        reason = await agent_mutation_block(db, settings, user_id=user_id, mode=run.mode, symbol=run.symbol)
        if reason is not None:
            return _result(order, request_id, "PENDING" if claim else "REJECTED", [reason])

    if claim is None:
        if run is not None and await pending_agent_cancel(db, order.id):
            return _result(order, request_id, "REJECTED", ["CANCELLATION_PENDING"])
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
            final = await _event(db, order, "AMEND_RESULT", request_id)
            if final is not None:
                return _result(order, request_id, final.payload["outcome"], final.payload["reason_codes"])
            if order.status in TERMINAL_STATES:
                return await _finish(db, order, request_id, "TERMINAL")
            if (
                order.status not in {OrderState.ACKNOWLEDGED, OrderState.PARTIALLY_FILLED}
                or prior_terms != (order.price, order.quantity, order.filled_quantity)
            ):
                return await _finish(db, order, request_id, "REJECTED", ["ORDER_CHANGED_RECONCILE_FIRST"])
            if run is not None:
                reason = await agent_mutation_block(db, settings, user_id=user_id, mode=run.mode, symbol=run.symbol)
                if reason is not None:
                    return await _finish(db, order, request_id, "REJECTED", [reason])
                if await pending_agent_cancel(db, order.id):
                    return await _finish(db, order, request_id, "REJECTED", ["CANCELLATION_PENDING"])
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

        outcome = await ExecutionEngine(client, get_sessionmaker()).confirm_amendment(
            db, order, request_id=str(request_id), price=payload.price, quantity=payload.quantity, ack=ack,
        )
        await db.commit()
        if outcome is not None:
            return _result(order, request_id, outcome)
        return _result(order, request_id, "PENDING", ["EXCHANGE_OUTCOME_UNCONFIRMED"])
    finally:
        await client.aclose()


async def amend_agent_order(
    session_factory: async_sessionmaker[AsyncSession], settings: Settings, *,
    user_id: uuid.UUID, run_id: uuid.UUID, action: AmendOrderAction,
) -> AgentAmendResult:
    payload = ExecuteAmendOrderRequest(request_id=run_id, price=action.price, quantity=action.quantity)
    async with session_factory() as db:
        try:
            result = await amend_order(
                db, settings, user_id=user_id, order_id=action.order_id, payload=payload, agent_run_id=run_id,
            )
        except AppError as exc:
            return AgentAmendResult(
                order_id=action.order_id, request_id=run_id, outcome="REJECTED", reason_codes=[exc.code.value],
            )
    return AgentAmendResult(
        order_id=action.order_id, request_id=result.request_id, outcome=result.outcome,
        order=AgentOrderOut.model_validate(result.order), reason_codes=result.reason_codes,
    )
