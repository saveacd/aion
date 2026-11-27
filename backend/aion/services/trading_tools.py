"""Account-scoped entry points for the existing Binance execution service."""

from __future__ import annotations

import datetime as dt
import uuid
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aion.core.config import Settings, TradingMode
from aion.core.db import get_sessionmaker
from aion.core.errors import AppError, ErrorCode
from aion.execution.engine import ExecutionEngine, ExecutionError
from aion.execution.reconcile import LIVE_ORDER_STATUSES
from aion.execution.state import TERMINAL_STATES
from aion.models.account import AccountSnapshot, PositionSnapshot
from aion.models.base import utcnow
from aion.models.trading import Fill, Order, OrderEvent, RiskDecision, TradeIntent
from aion.schemas.trading import (
    AccountOut,
    FillOut,
    OrderDetail,
    OrderEventOut,
    OrderOut,
    PortfolioOut,
    PositionOut,
)
from aion.services.live_trading import LIVE_MODES, execute_live_entry, resolve_live_client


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


async def get_order_status(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    order_id: uuid.UUID,
    administrative_read: bool = False,
) -> OrderDetail:
    """Read the persisted status and its evidence without signing an exchange request."""
    order = await db.get(Order, order_id)
    if order is None or (not administrative_read and order.user_id != user_id):
        raise AppError(ErrorCode.NOT_FOUND, "Order not found.")
    events = await db.scalars(
        select(OrderEvent).where(OrderEvent.order_id == order.id)
        .order_by(OrderEvent.created_at, OrderEvent.id)
    )
    fills = await db.scalars(
        select(Fill).where(Fill.order_id == order.id).order_by(Fill.traded_at, Fill.id)
    )
    detail = OrderDetail.model_validate(order)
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
