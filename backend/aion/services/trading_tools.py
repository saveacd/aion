"""Account-scoped entry points for the existing Binance execution service."""

from __future__ import annotations

import datetime as dt
import logging
import uuid
from collections.abc import Sequence
from decimal import Decimal
from typing import Any

from redis.exceptions import RedisError
from sqlalchemy import Select, func, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aion.core.config import Settings, TradingMode
from aion.core.db import get_sessionmaker
from aion.core.errors import AppError, ErrorCode
from aion.exchange.errors import ExchangeError
from aion.execution.engine import ExecutionEngine, ExecutionError
from aion.execution.reconcile import LIVE_ORDER_STATUSES
from aion.execution.state import TERMINAL_STATES, OrderState
from aion.models.account import AccountSnapshot, PositionSnapshot, TradingControlState
from aion.models.agent import AgentMessage, AgentRun
from aion.models.autopilot import LivePosition
from aion.models.base import utcnow
from aion.models.market import MarketSnapshot
from aion.models.trading import Fill, Order, OrderEvent, RiskDecision, TradeIntent
from aion.risk.service import snapshot_status
from aion.schemas.market import TickerOut
from aion.schemas.trading import (
    AccountOut,
    AgentCancelResult,
    AgentCloseResult,
    AgentOrderOut,
    AgentProtectionResult,
    AmendOrderPreview,
    CancelOrderResult,
    ClosePositionAction,
    FillOut,
    ManageProtectiveOrdersAction,
    OrderDetail,
    OrderEventOut,
    OrderOut,
    PortfolioOut,
    PositionOut,
    RiskStateOut,
    TradingReadQuery,
)
from aion.services.live_trading import (
    LIVE_MODES,
    AgentExitRequest,
    AgentProtectionRequest,
    agent_mutation_block,
    close_live_position,
    ensure_protection,
    execute_live_entry,
    pending_protection_handoffs,
    resolve_live_client,
)
from aion.services.market_stream import latest_price, recent_market_events

logger = logging.getLogger(__name__)


async def preview_order_amendment(
    db: AsyncSession, *, user_id: uuid.UUID, order_id: uuid.UUID,
    price: Decimal, quantity: Decimal,
) -> AmendOrderPreview:
    """Check a conservative amendment envelope against the local order ledger."""
    order = await db.get(Order, order_id)
    if order is None or order.user_id != user_id:
        raise AppError(ErrorCode.NOT_FOUND, "Order not found.")
    if (
        order.mode not in LIVE_MODES or order.purpose != "ENTRY" or order.reduce_only
        or order.order_type != "LIMIT" or order.time_in_force != "GTC"
        or order.status not in {OrderState.ACKNOWLEDGED, OrderState.PARTIALLY_FILLED}
        or order.price is None or order.price <= 0 or order.side not in {"BUY", "SELL"}
    ):
        raise AppError(ErrorCode.CONFLICT, "Only working GTC entry limits support amendment previews.")
    if not price.is_finite() or not quantity.is_finite() or price <= 0 or quantity <= 0:
        raise AppError(ErrorCode.VALIDATION_ERROR, "Price and total quantity must be finite and positive.")
    if (
        quantity <= order.filled_quantity or quantity > order.quantity
        or price * quantity > order.price * order.quantity
        or (order.side == "BUY" and price > order.price)
        or (order.side == "SELL" and price < order.price)
    ):
        raise AppError(ErrorCode.CONFLICT, "Proposed change exceeds the local amendment envelope.")
    return AmendOrderPreview(
        order_id=order.id,
        status=order.status,
        proposed_price=price,
        proposed_total_quantity=quantity,
        filled_quantity=order.filled_quantity,
        proposed_remaining_quantity=quantity - order.filled_quantity,
    )


async def place_order(
    session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    *,
    user_id: uuid.UUID,
    mode: str,
    intent_id: uuid.UUID,
    decision_id: uuid.UUID,
) -> Order | None:
    """Execute the saved entry intent approved by the independent risk engine."""
    if mode not in LIVE_MODES:
        raise PermissionError("unsupported live mode")
    async with session_factory() as db:
        intent = await db.get(TradeIntent, intent_id)
        decision = await db.get(RiskDecision, decision_id)
        if (
            intent is None or decision is None
            or intent.user_id != user_id or decision.user_id != user_id
            or intent.mode != mode or decision.mode != mode
            or decision.intent_id != intent.id or decision.symbol != intent.symbol
            or not decision.approved or intent.status != "APPROVED"
            or intent.intent_type != "ENTRY"
            or intent.expires_at <= utcnow()
        ):
            raise PermissionError("no active entry intent with a matching approved account risk decision")
    return await execute_live_entry(
        session_factory, settings, user_id=user_id, intent=intent, decision=decision, mode=mode,
    )


async def cancel_order(
    db: AsyncSession,
    settings: Settings,
    *,
    user_id: uuid.UUID,
    order_id: uuid.UUID,
    allow_operator_fallback: bool = False,
) -> Order:
    """Cancel an owned order under a lock. The caller commits the audit."""
    order = await db.get(Order, order_id, with_for_update=True)
    if order is None or order.user_id != user_id:
        raise AppError(ErrorCode.NOT_FOUND, "Order not found.")
    if order.mode not in LIVE_MODES:
        raise AppError(ErrorCode.CONFLICT, "模拟盘订单会立即成交，没有可撤销的挂单。")
    if order.status in TERMINAL_STATES:
        return order
    if order.purpose == "PROTECTIVE":
        raise AppError(ErrorCode.CONFLICT, "该保护单由托管执行服务维护，订单撤单接口仅支持其他委托。")

    client = await resolve_live_client(
        db, settings, user_id, order.mode, allow_operator_fallback=allow_operator_fallback,
    )
    if client is None:
        raise AppError(ErrorCode.UPSTREAM_UNAVAILABLE, "未找到可用交易所 API Key，撤单未提交。", http_status=501)
    try:
        await ExecutionEngine(client, get_sessionmaker()).cancel_in_session(db, order)
    except ExecutionError as exc:
        raise AppError(ErrorCode.CONFLICT, str(exc)) from exc
    finally:
        await client.aclose()
    return order


def _agent_cancel_result(order: Order) -> AgentCancelResult:
    return AgentCancelResult(
        order_id=order.id,
        order=CancelOrderResult(
            order_id=order.id, canceled=order.status == OrderState.CANCELED,
            client_order_id=order.client_order_id, exchange_order_id=order.exchange_order_id,
            status=order.status, filled_quantity=order.filled_quantity,
            remaining_quantity=max(Decimal(0), order.quantity - order.filled_quantity),
        ),
        reason_codes=["EXCHANGE_OUTCOME_UNCONFIRMED"] if order.status not in TERMINAL_STATES else [],
    )


def agent_entry_orders(user_id: uuid.UUID, mode: str, symbol: str) -> Select[tuple[Order]]:
    return (
        select(Order).join(TradeIntent, TradeIntent.id == Order.intent_id)
        .join(AgentRun, AgentRun.id == TradeIntent.run_id).where(
            Order.user_id == user_id, Order.mode == mode, Order.symbol == symbol,
            Order.purpose == "ENTRY", Order.reduce_only.is_(False),
            TradeIntent.user_id == user_id, TradeIntent.mode == mode, TradeIntent.symbol == symbol,
            TradeIntent.intent_type == "ENTRY",
            AgentRun.user_id == user_id, AgentRun.mode == mode, AgentRun.symbol == symbol,
            AgentRun.trigger == "autopilot",
        )
    )


async def has_working_agent_entry(db: AsyncSession, *, user_id: uuid.UUID, mode: str, symbol: str) -> bool:
    working = agent_entry_orders(user_id, mode, symbol).where(Order.status.in_(LIVE_ORDER_STATUSES))
    return bool(await db.scalar(select(working.exists())))


async def pending_agent_cancel(db: AsyncSession, order_id: uuid.UUID) -> bool:
    request = select(OrderEvent.id).where(
        OrderEvent.order_id == order_id, OrderEvent.event_type == "AGENT_CANCEL_REQUEST",
        OrderEvent.payload["aborted"].as_boolean().is_(False),
    )
    return bool(await db.scalar(select(request.exists())))


async def cancel_agent_order(
    session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    *,
    user_id: uuid.UUID,
    mode: str,
    symbol: str,
    run_id: uuid.UUID,
    order_id: uuid.UUID,
) -> AgentCancelResult:
    """Cancel an autopilot entry once and query the exchange on subsequent calls."""
    async with session_factory() as db:
        order = await db.scalar(
            agent_entry_orders(user_id, mode, symbol).where(Order.id == order_id).with_for_update(of=Order)
        )
        if order is None:
            return AgentCancelResult(order_id=order_id, reason_codes=["ORDER_NOT_FOUND"])
        if order.status in TERMINAL_STATES:
            return _agent_cancel_result(order)

        scope = {"user_id": user_id, "mode": mode, "symbol": symbol}
        reason = await agent_mutation_block(db, settings, **scope)
        if reason is not None:
            return AgentCancelResult(order_id=order_id, reason_codes=[reason])
        if order.status not in LIVE_ORDER_STATUSES:
            return AgentCancelResult(order_id=order_id, reason_codes=["ORDER_NOT_CANCELLABLE"])

        claim = None
        if order.status not in {OrderState.UNKNOWN, OrderState.CANCEL_PENDING} and not await pending_agent_cancel(db, order.id):
            claim = OrderEvent(
                order_id=order.id, event_type="AGENT_CANCEL_REQUEST", from_status=order.status,
                payload={"run_id": str(run_id), "aborted": False},
            )
            db.add(claim)
            await db.commit()
            await db.refresh(order, with_for_update=True)
            if order.status in TERMINAL_STATES:
                return _agent_cancel_result(order)
            reason = await agent_mutation_block(db, settings, **scope)
            if order.status not in LIVE_ORDER_STATUSES:
                reason = "ORDER_NOT_CANCELLABLE"

        client = None
        if reason is None:
            client = await resolve_live_client(db, settings, user_id, mode, allow_operator_fallback=False)
            if client is None:
                reason = "EXCHANGE_ACCOUNT_UNAVAILABLE"
        if client is None:
            if claim is not None:
                claim.payload = {**claim.payload, "aborted": True, "reason_code": reason}
                await db.commit()
            return AgentCancelResult(order_id=order_id, reason_codes=[reason or "EXCHANGE_ACCOUNT_UNAVAILABLE"])

        try:
            await ExecutionEngine(client, session_factory).cancel_in_session(db, order, confirm_only=claim is None)
            await db.commit()
            return _agent_cancel_result(order)
        finally:
            await client.aclose()


async def get_order_status(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    order_id: uuid.UUID,
    administrative_read: bool = False,
    mode: str | None = None,
    symbol: str | None = None,
    include_evidence: bool = True,
) -> OrderDetail:
    """Read the persisted status and its evidence without signing an exchange request."""
    order = await db.get(Order, order_id)
    if (
        order is None or (not administrative_read and order.user_id != user_id)
        or (mode is not None and order.mode != mode) or (symbol is not None and order.symbol != symbol)
    ):
        raise AppError(ErrorCode.NOT_FOUND, "Order not found.")
    detail = OrderDetail.model_validate(order)
    if not include_evidence:
        return detail
    events = await db.scalars(
        select(OrderEvent).where(OrderEvent.order_id == order.id)
        .order_by(OrderEvent.created_at, OrderEvent.id)
    )
    fills = await db.scalars(
        select(Fill).where(Fill.order_id == order.id).order_by(Fill.traded_at, Fill.id)
    )
    detail.events = [OrderEventOut.model_validate(event) for event in events]
    detail.fills = [FillOut.model_validate(fill) for fill in fills]
    return detail


async def get_open_orders(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    mode: str,
    symbol: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> tuple[list[OrderOut], int]:
    """Return the account's locally tracked exchange orders, including uncertain outcomes."""
    mode = mode.upper()
    if mode not in LIVE_MODES:
        raise AppError(ErrorCode.VALIDATION_ERROR, "Select TESTNET or MAINNET for open orders.")
    filters = [
        Order.user_id == user_id,
        Order.mode == mode,
        Order.status.in_(LIVE_ORDER_STATUSES),
    ]
    if symbol:
        filters.append(Order.symbol == symbol.upper())
    total = await db.scalar(select(func.count()).select_from(Order).where(*filters))
    rows = await db.scalars(
        select(Order).where(*filters).order_by(Order.created_at.desc(), Order.id)
        .limit(limit).offset(offset)
    )
    return [OrderOut.model_validate(row) for row in rows], int(total or 0)

async def get_fills(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    mode: TradingMode | None = None,
    symbol: str | None = None,
    order_id: uuid.UUID | None = None,
    limit: int = 50,
    offset: int = 0,
    administrative_read: bool = False,
) -> tuple[list[FillOut], int]:
    """Read fills paired with their orders so account and mode cannot be mixed."""
    filters = []
    if mode is not None:
        filters.append(Order.mode == mode.value)
    if mode is not None or not administrative_read:
        filters.append(Order.user_id == user_id)
    if symbol:
        filters.append(Fill.symbol == symbol.upper())
    if order_id:
        filters.append(Fill.order_id == order_id)
    total = await db.scalar(select(func.count()).select_from(Fill).join(Order).where(*filters))
    rows = await db.scalars(
        select(Fill).join(Order).where(*filters).order_by(Fill.traded_at.desc(), Fill.id)
        .limit(limit).offset(offset)
    )
    return [FillOut.model_validate(row) for row in rows], int(total or 0)


ACCOUNT_STALE_SECONDS = 300


def _to_position(row: PositionSnapshot) -> PositionOut:
    notional: Decimal | None = None
    reference_price = row.mark_price or row.entry_price
    if reference_price is not None and row.quantity:
        notional = reference_price * row.quantity

    pnl_pct: Decimal | None = None
    if row.quantity and row.entry_price:
        cost = row.entry_price * row.quantity
        if cost:
            pnl_pct = (row.unrealized_pnl / cost) * Decimal("100")

    return PositionOut(
        symbol=row.symbol,
        position_side=row.position_side,
        quantity=row.quantity,
        entry_price=row.entry_price,
        mark_price=row.mark_price,
        unrealized_pnl=row.unrealized_pnl,
        unrealized_pnl_pct=pnl_pct,
        liquidation_price=row.liquidation_price,
        leverage=row.leverage,
        margin_mode=row.margin_mode,
        notional_usd=notional,
        has_stop_loss=row.has_stop_loss,
        has_take_profit=row.has_take_profit,
        stop_loss_price=row.stop_loss_price,
        take_profit_price=row.take_profit_price,
        protection_verified=row.protection_verified_at is not None,
    )


def _is_stale(captured_at: dt.datetime | None) -> bool:
    if captured_at is None:
        return True
    return (utcnow() - captured_at).total_seconds() > ACCOUNT_STALE_SECONDS


async def get_positions(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    mode: str,
    captured_at: dt.datetime,
) -> list[PositionOut]:
    """Read open positions for one completed snapshot batch."""
    rows = await db.scalars(
        select(PositionSnapshot).where(
            PositionSnapshot.user_id == user_id,
            PositionSnapshot.mode == mode,
            PositionSnapshot.captured_at == captured_at,
            PositionSnapshot.quantity != 0,
        ).order_by(PositionSnapshot.symbol, PositionSnapshot.position_side, PositionSnapshot.id)
    )
    return [_to_position(row) for row in rows]


async def get_account_state(
    db: AsyncSession, *, user_id: uuid.UUID, mode: str
) -> PortfolioOut | None:
    """Read balances and positions from the latest completed batch for this account."""
    snapshot = await db.scalar(
        select(AccountSnapshot).where(
            AccountSnapshot.user_id == user_id, AccountSnapshot.mode == mode,
        ).order_by(AccountSnapshot.captured_at.desc(), AccountSnapshot.id).limit(1)
    )
    if snapshot is None:
        return None
    rows = await get_positions(db, user_id=user_id, mode=mode, captured_at=snapshot.captured_at)
    account = AccountOut.model_validate(snapshot)
    account.open_positions = len(rows)
    account.stale = _is_stale(snapshot.captured_at)
    return PortfolioOut(account=account, positions=rows)

async def get_market_snapshot(db: AsyncSession, settings: Settings, symbol: str) -> TickerOut | None:
    """Read public market data with explicit price and order book timestamps."""
    symbol = symbol.strip().upper()
    row = await db.scalar(
        select(MarketSnapshot).where(MarketSnapshot.symbol == symbol)
        .order_by(MarketSnapshot.captured_at.desc()).limit(1)
    )
    live = latest_price(symbol)
    now = utcnow()
    row_timestamp = (row.source_ts or row.captured_at) if row else None
    if live and (row_timestamp is None or live["ts"] >= row_timestamp):
        price, timestamp, change = live["price"], live["ts"], live.get("change_pct")
    elif row is not None:
        price, timestamp, change = row.last_price, row.source_ts or row.captured_at, None
    else:
        return None

    depth = recent_market_events(symbol).get("depthUpdate")
    spread = book_timestamp = None
    if depth:
        bid = Decimal(str(depth["bids"][0][0]))
        ask = Decimal(str(depth["asks"][0][0]))
        spread = (ask - bid) * 20_000 / (ask + bid)
        book_timestamp = dt.datetime.fromisoformat(depth["captured_at"])
    age = (now - timestamp).total_seconds()
    return TickerOut(
        symbol=symbol,
        last_price=price,
        mark_price=row.mark_price if row else None,
        index_price=row.index_price if row else None,
        price_change_pct_24h=change,
        volume_24h=row.volume_24h if row else None,
        source_ts=timestamp,
        spread_bps=spread,
        book_source_ts=book_timestamp,
        stale=not -1 <= age <= settings.market_stale_seconds,
    )

async def get_risk_state(
    db: AsyncSession, settings: Settings, *, user_id: uuid.UUID, mode: TradingMode,
) -> RiskStateOut:
    """Return known account-level blocks; order approval is evaluated separately."""
    snapshot = await snapshot_status(db, mode.value, user_id=user_id)
    controls = await db.get(TradingControlState, 1)
    captured_at = snapshot["snapshot_at"]
    stale = _is_stale(captured_at)
    reason_codes = []
    for blocked, reason in (
        (stale, "ACCOUNT_SNAPSHOT_UNAVAILABLE"),
        (mode is TradingMode.MAINNET and not settings.mainnet_enabled, "MAINNET_DISABLED"),
        (not snapshot["exchange_connected"], "EXCHANGE_DISCONNECTED"),
        (snapshot["reconciliation_blocking"], "RECONCILIATION_BLOCKING"),
        (controls and controls.emergency_stop, "EMERGENCY_STOP"),
        (controls and controls.stop_new_trades, "STOP_NEW_TRADES"),
        (controls and controls.pause_ai, "AI_PAUSED"),
    ):
        if blocked:
            reason_codes.append(reason)
    return RiskStateOut(
        mode=mode.value,
        snapshot_at=captured_at,
        snapshot_stale=stale,
        reconciliation_blocking=snapshot["reconciliation_blocking"],
        exchange_connected=snapshot["exchange_connected"],
        reason_codes=reason_codes,
    )


def _agent_order(order: OrderOut) -> dict[str, Any]:
    return AgentOrderOut.model_validate(order).model_dump(mode="json")


async def _latest_amendment(db: AsyncSession, order_id: uuid.UUID) -> dict[str, Any] | None:
    events = select(OrderEvent).where(OrderEvent.order_id == order_id)
    claim = await db.scalar(
        events.where(OrderEvent.event_type == "AMEND_REQUEST")
        .order_by(OrderEvent.created_at.desc(), OrderEvent.id.desc()).limit(1)
    )
    if claim is None:
        return None
    request_id = claim.payload["request_id"]
    result = await db.scalar(
        events.where(
            OrderEvent.event_type == "AMEND_RESULT", OrderEvent.payload["request_id"].as_string() == request_id,
        ).order_by(OrderEvent.created_at.desc(), OrderEvent.id.desc()).limit(1)
    )
    return {
        "request_id": request_id, "price": claim.payload["price"], "quantity": claim.payload["quantity"],
        "outcome": result.payload["outcome"] if result is not None else "PENDING",
        "reason_codes": result.payload["reason_codes"] if result is not None else ["EXCHANGE_OUTCOME_UNCONFIRMED"],
    }


async def _latest_agent_entry(
    db: AsyncSession, *, user_id: uuid.UUID, mode: TradingMode, symbol: str,
) -> dict[str, Any] | None:
    intent = await db.scalar(
        select(TradeIntent).join(AgentRun, AgentRun.id == TradeIntent.run_id).where(
            TradeIntent.user_id == user_id, TradeIntent.mode == mode.value, TradeIntent.symbol == symbol,
            TradeIntent.intent_type == "ENTRY", AgentRun.user_id == user_id, AgentRun.trigger == "autopilot",
            AgentRun.mode == mode.value, AgentRun.symbol == symbol,
        ).order_by(TradeIntent.created_at.desc(), TradeIntent.id.desc()).limit(1)
    )
    if intent is None:
        return None

    order = await db.scalar(
        select(Order).where(
            Order.intent_id == intent.id, Order.user_id == user_id, Order.mode == mode.value,
            Order.symbol == symbol, Order.purpose == "ENTRY",
        ).order_by(Order.submit_attempts.desc(), Order.created_at.desc(), Order.id.desc()).limit(1)
    )
    decision_query = select(RiskDecision).where(
        RiskDecision.intent_id == intent.id, RiskDecision.user_id == user_id,
        RiskDecision.mode == mode.value, RiskDecision.symbol == symbol,
    )
    if order is not None and order.risk_decision_id is not None:
        decision_query = decision_query.where(RiskDecision.id == order.risk_decision_id)
    decision = await db.scalar(decision_query.order_by(RiskDecision.decided_at.desc(), RiskDecision.id.desc()).limit(1))
    reason_codes = [str(code) for code in decision.reason_codes] if decision is not None and not decision.approved else []
    if intent.rejection_code and intent.rejection_code not in reason_codes:
        reason_codes.append(intent.rejection_code)
    if order is not None and order.error_code and order.error_code not in reason_codes:
        reason_codes.append(order.error_code)
    return {
        "name": "place_order",
        "intent_id": str(intent.id),
        "risk_decision_id": str(decision.id) if decision is not None else None,
        "intent_status": intent.status,
        "order": _agent_order(OrderOut.model_validate(order)) if order is not None else None,
        "reason_codes": reason_codes,
    }


async def read_agent_trading_tools(
    db: AsyncSession, settings: Settings, *, user_id: uuid.UUID, mode: TradingMode, symbol: str,
    queries: Sequence[TradingReadQuery],
) -> list[dict[str, Any]]:
    """Run a bounded read batch using the analysis run's scope."""
    if mode not in LIVE_MODES:
        raise ValueError("Live trading tool reads require TESTNET or MAINNET")
    portfolio = None
    if any(query.name in {"get_account_state", "get_positions"} for query in queries):
        portfolio = await get_account_state(db, user_id=user_id, mode=mode.value)
    results = []
    for query in queries:
        data: Any = None
        reason_code = None
        if query.name in {"get_account_state", "get_positions"}:
            if portfolio is None:
                reason_code = "ACCOUNT_SNAPSHOT_UNAVAILABLE"
            elif query.name == "get_account_state":
                data = portfolio.account.model_dump(mode="json")
            else:
                data = {
                    "captured_at": portfolio.account.captured_at,
                    "stale": portfolio.account.stale,
                    "positions": [
                        position.model_dump(mode="json") for position in portfolio.positions
                        if position.symbol == symbol
                    ],
                }
        elif query.name == "get_market_snapshot":
            snapshot = await get_market_snapshot(db, settings, symbol)
            if snapshot is None:
                reason_code = "MARKET_SNAPSHOT_UNAVAILABLE"
            else:
                data = snapshot.model_dump(mode="json")
        elif query.name == "get_open_orders":
            orders, total = await get_open_orders(db, user_id=user_id, mode=mode.value, symbol=symbol, limit=5)
            data = {"items": [_agent_order(order) for order in orders], "total": total}
        elif query.name == "get_order_status":
            try:
                order = await get_order_status(
                    db, user_id=user_id, order_id=query.order_id, mode=mode.value, symbol=symbol,
                    include_evidence=False,
                )
            except AppError as exc:
                if exc.code is not ErrorCode.NOT_FOUND:
                    raise
                reason_code = exc.code.value
            else:
                data = _agent_order(order)
                data["last_amendment"] = await _latest_amendment(db, order.id)
        elif query.name == "get_fills":
            fills, total = await get_fills(
                db, user_id=user_id, mode=mode, symbol=symbol, order_id=query.order_id, limit=5,
            )
            data = {"items": [fill.model_dump(mode="json") for fill in fills], "total": total}
        elif query.name == "get_risk_state":
            state = await get_risk_state(db, settings, user_id=user_id, mode=mode)
            data = state.model_dump(mode="json")
            data["last_place_order"] = await _latest_agent_entry(db, user_id=user_id, mode=mode, symbol=symbol)
            tool = AgentMessage.structured["name"].as_string()
            reports = await db.scalars(
                select(AgentMessage.structured).join(AgentRun).where(
                    AgentRun.user_id == user_id, AgentRun.mode == mode.value, AgentRun.symbol == symbol,
                    AgentRun.trigger == "autopilot", AgentMessage.agent_name == "trading_tools",
                    tool.in_(("cancel_order", "amend_order", "close_position", "manage_protective_orders")),
                ).ext(distinct_on(tool)).order_by(tool, AgentMessage.created_at.desc(), AgentMessage.id.desc())
            )
            latest = {report["name"]: report for report in reports}
            data["last_cancel_order"] = latest.get("cancel_order")
            data["last_amend_order"] = latest.get("amend_order")
            data["last_close_position"] = latest.get("close_position")
            data["last_protection"] = latest.get("manage_protective_orders")
        results.append({"name": query.name, "data": data, "reason_code": reason_code})
    return results


async def close_position(
    db: AsyncSession, settings: Settings, *, user_id: uuid.UUID, position_id: uuid.UUID,
    allow_operator_fallback: bool = False,
) -> tuple[LivePosition, bool]:
    """Request a full exit of an owned managed position using the existing executor."""
    position = await db.get(LivePosition, position_id)
    if position is None or position.user_id != user_id or position.mode not in LIVE_MODES:
        raise AppError(ErrorCode.NOT_FOUND, "持仓不存在。")
    if position.status != "OPEN":
        raise AppError(ErrorCode.CONFLICT, "该持仓已平仓。")

    await db.commit()
    try:
        closed = await close_live_position(
            get_sessionmaker(), settings, position_id, allow_operator_fallback=allow_operator_fallback,
        )
    except (ExchangeError, RedisError):
        closed = False
    return position, closed


async def close_agent_position(
    session_factory: async_sessionmaker[AsyncSession], settings: Settings, *,
    user_id: uuid.UUID, run_id: uuid.UUID, action: ClosePositionAction,
) -> AgentCloseResult:
    request = AgentExitRequest(run_id=run_id, percentage=action.percentage)
    ids = {"position_id": action.position_id, "request_id": run_id}
    async with session_factory() as db:
        run = await db.get(AgentRun, run_id)
        position = await db.get(LivePosition, action.position_id)
        if (
            run is None or position is None or run.user_id != user_id or position.user_id != user_id
            or run.trigger != "autopilot" or position.mode not in LIVE_MODES
            or position.mode != run.mode or position.symbol != run.symbol
        ):
            return AgentCloseResult(**ids, outcome="REJECTED", reason_codes=["POSITION_NOT_FOUND"])

    try:
        await close_live_position(session_factory, settings, action.position_id, reason="AGENT", agent_request=request)
    except AppError as exc:
        code = exc.details.get("reason_code", exc.code.value)
        return AgentCloseResult(
            **ids, outcome="PENDING" if code == "EXIT_IN_PROGRESS" else "REJECTED",
            position_status=position.status, remaining_position_quantity=position.quantity,
            reason_codes=exc.details.get("reason_codes", [code]),
        )
    except (ExchangeError, RedisError) as exc:
        # An operation can fail after its request was committed. Read the durable state.
        logger.warning("agent exit interrupted for position=%s: %s", action.position_id, type(exc).__name__)

    async with session_factory() as db:
        position = await db.get(LivePosition, action.position_id)
        order = await db.scalar(select(Order).join(OrderEvent).where(
            Order.client_order_id == request.client_order_id, Order.user_id == user_id,
            Order.mode == run.mode, Order.symbol == run.symbol,
            OrderEvent.event_type == "EXIT_REQUEST",
            OrderEvent.payload["position_id"].as_string() == str(action.position_id),
            OrderEvent.payload["percentage"].as_integer() == request.percentage,
        ))
    if position is None:
        return AgentCloseResult(**ids, outcome="REJECTED", reason_codes=["POSITION_NOT_FOUND"])
    reasons = []
    if position.status == "CLOSED":
        outcome = "CLOSED"
    elif position.exit_order_id is not None and (order is None or position.exit_order_id == order.id):
        outcome = "PENDING"
        reasons = ["EXCHANGE_OUTCOME_UNCONFIRMED"]
    elif order is not None and order.filled_quantity > 0:
        outcome = "REDUCED"
    else:
        outcome = "REJECTED"
        reasons = [(order.error_code or f"EXIT_{order.status}") if order is not None else "EXIT_NOT_SUBMITTED"]
    return AgentCloseResult(
        **ids, outcome=outcome, position_status=position.status,
        remaining_position_quantity=0 if position.status == "CLOSED" else position.quantity,
        order=AgentOrderOut.model_validate(order) if order is not None else None, reason_codes=reasons,
    )


async def manage_agent_protection(
    session_factory: async_sessionmaker[AsyncSession], settings: Settings, *,
    user_id: uuid.UUID, run_id: uuid.UUID, action: ManageProtectiveOrdersAction,
) -> AgentProtectionResult:
    ids = {"position_id": action.position_id, "request_id": run_id}
    async with session_factory() as db:
        run = await db.get(AgentRun, run_id)
        position = await db.get(LivePosition, action.position_id)
        if (
            run is None or position is None or run.user_id != user_id or position.user_id != user_id
            or run.trigger != "autopilot" or position.mode not in LIVE_MODES
            or position.mode != run.mode or position.symbol != run.symbol
        ):
            return AgentProtectionResult(**ids, outcome="REJECTED", reason_codes=["POSITION_NOT_FOUND"])
        if position.status != "OPEN":
            return AgentProtectionResult(**ids, outcome="REJECTED", reason_codes=["POSITION_CLOSED"])
        blocked = await agent_mutation_block(db, settings, user_id=user_id, mode=run.mode, symbol=run.symbol)
        if blocked:
            return AgentProtectionResult(**ids, outcome="REJECTED", reason_codes=[blocked])
        client = await resolve_live_client(db, settings, user_id, run.mode, allow_operator_fallback=False)
    if client is None:
        return AgentProtectionResult(**ids, outcome="REJECTED", reason_codes=["EXCHANGE_ACCOUNT_UNAVAILABLE"])

    try:
        performed = await ensure_protection(
            client, session_factory, action.position_id,
            agent_request=AgentProtectionRequest(
                run_id, settings, action.operation == "REPAIR",
                adjustment_leg=action.leg.lower() if action.leg is not None else None,
                trigger_price=action.trigger_price,
            ),
        )
    except AppError as exc:
        reasons = exc.details.get("reason_codes", [exc.code.value])
        return AgentProtectionResult(
            **ids, outcome="PENDING" if "PROTECTION_CHANGE_PENDING" in reasons else "REJECTED", reason_codes=reasons,
        )
    except (ExchangeError, RedisError):
        return AgentProtectionResult(**ids, outcome="PENDING", reason_codes=["PROTECTION_CHECK_UNAVAILABLE"])
    finally:
        await client.aclose()
    if not performed:
        return AgentProtectionResult(**ids, outcome="PENDING", reason_codes=["POSITION_BUSY"])

    async with session_factory() as db:
        current = await db.get(LivePosition, action.position_id)
        if current is None or current.status != "OPEN":
            return AgentProtectionResult(**ids, outcome="REJECTED", reason_codes=["POSITION_CLOSED"])
        handoff_pending = bool(await pending_protection_handoffs(db, current))
        actions = select(OrderEvent.order_id).where(
            OrderEvent.event_type == "PROTECTION_REQUEST",
            OrderEvent.payload["position_id"].as_string() == str(action.position_id),
        )
        orders = list(await db.scalars(select(Order).where(
            Order.user_id == user_id, Order.mode == run.mode, Order.symbol == run.symbol, Order.purpose == "PROTECTIVE",
            Order.position_side == current.position_side,
            (Order.exchange_order_id.in_((current.sl_order_id, current.tp_order_id))) | (Order.id.in_(actions)),
        ).order_by(Order.created_at.desc(), Order.id.desc()).limit(6)))
        action_errors = list(await db.scalars(select(Order.error_code).join(OrderEvent).where(
            Order.id.in_([order.id for order in orders]),
            Order.status == OrderState.REJECTED, Order.error_code.is_not(None),
            OrderEvent.event_type == "PROTECTION_REQUEST",
            OrderEvent.payload["run_id"].as_string() == str(run_id),
        )))
    state = current.protection_status
    desired = current.stop_loss if action.leg == "SL" else current.take_profit
    if action.operation == "ADJUST" and action_errors:
        outcome, reasons = "REJECTED", sorted(set(action_errors))
    elif handoff_pending:
        outcome, reasons = "PENDING", ["PREVIOUS_PROTECTION_CANCEL_UNCONFIRMED"]
    elif state == "UNKNOWN" or any(
        order.status in {OrderState.SUBMITTED, OrderState.UNKNOWN, OrderState.CANCEL_PENDING} for order in orders
    ):
        outcome, reasons = "PENDING", ["PROTECTION_UNCONFIRMED"]
    elif action.operation == "ADJUST" and action.trigger_price != desired:
        outcome, reasons = "INCOMPLETE", ["TRIGGER_NOT_APPLIED"]
    elif state == "ACTIVE":
        outcome, reasons = "ACTIVE", []
    elif action_errors:
        outcome, reasons = "REJECTED", sorted(set(action_errors))
    else:
        outcome, reasons = "INCOMPLETE", ["PROTECTION_NOT_CONFIGURED" if state == "NONE" else "PROTECTION_INCOMPLETE"]
    return AgentProtectionResult(
        **ids, outcome=outcome, protection_status=state, stop_loss_order_id=current.sl_order_id,
        take_profit_order_id=current.tp_order_id,
        stop_loss=current.stop_loss, take_profit=current.take_profit,
        orders=[AgentOrderOut.model_validate(order) for order in orders], reason_codes=reasons,
    )
