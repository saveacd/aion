"""Account-scoped entry points for the existing Binance execution service."""

from __future__ import annotations

import uuid

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aion.core.config import Settings
from aion.core.db import get_sessionmaker
from aion.core.errors import AppError, ErrorCode
from aion.execution.engine import ExecutionEngine, ExecutionError
from aion.execution.state import TERMINAL_STATES
from aion.models.base import utcnow
from aion.models.trading import Order, RiskDecision, TradeIntent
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
