"""Trading intents, orders and fills.

Nothing here may fabricate execution results: the risk engine and execution
engine are separate modules, and when they are absent the API says so (501)
instead of pretending a trade was approved or placed.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Awaitable, Callable
from typing import Annotated, Any

from fastapi import APIRouter, Query, Request
from pydantic import Field
from sqlalchemy import func, select

from aion.api.deps import (
    CurrentUser,
    DbSession,
    SettingsDep,
    record_audit,
    record_system_event,
    scope_to_user,
)
from aion.core.config import TradingMode
from aion.core.errors import AppError, ErrorCode
from aion.execution.state import OrderState
from aion.models.base import utcnow
from aion.models.trading import Order, RiskDecision, TradeIntent
from aion.schemas.common import AionModel
from aion.schemas.trading import (
    AmendOrderPreview,
    AmendOrderRequest,
    AmendOrderResult,
    CancelOrderRequest,
    CancelOrderResult,
    ExecuteAmendOrderRequest,
    FillOut,
    IntentResult,
    OrderDetail,
    OrderOut,
    RiskDecisionOut,
    TradeIntentIn,
    TradeIntentOut,
)
from aion.services.order_amendment import amend_order
from aion.services.trading_tools import cancel_order as cancel_account_order
from aion.services.trading_tools import get_fills, get_open_orders, get_order_status, preview_order_amendment

router = APIRouter(prefix="/trading", tags=["trading"])

IntentResult.model_rebuild()

INTENT_TTL = dt.timedelta(minutes=5)

RiskEvaluator = Callable[[Any, TradeIntent], Awaitable[Any]]


def _load_risk_evaluator() -> RiskEvaluator | None:
    """Return the risk engine entry point if that module has been implemented."""
    try:
        from aion.risk.service import evaluate_intent
    except ImportError:
        return None
    return evaluate_intent


def _upstream_unavailable(message: str) -> AppError:
    return AppError(
        ErrorCode.UPSTREAM_UNAVAILABLE,
        message,
        http_status=501,
    )


class TradeIntentList(AionModel):
    items: list[TradeIntentOut] = Field(default_factory=list)
    total: int = 0
    limit: int
    offset: int


class OrderList(AionModel):
    items: list[OrderOut] = Field(default_factory=list)
    total: int = 0
    limit: int
    offset: int


class FillList(AionModel):
    items: list[FillOut] = Field(default_factory=list)
    total: int = 0
    limit: int
    offset: int


@router.post("/intents", response_model=IntentResult, status_code=201)
async def create_intent(
    payload: TradeIntentIn,
    request: Request,
    db: DbSession,
    settings: SettingsDep,
    user: CurrentUser,
) -> IntentResult:
    intent_key = payload.client_intent_key or f"{payload.symbol}-{uuid.uuid4().hex}"

    existing_stmt = scope_to_user(
        select(TradeIntent).where(TradeIntent.intent_key == intent_key),
        TradeIntent.user_id,
        user,
    )
    existing = (await db.execute(existing_stmt)).scalar_one_or_none()
    if existing is not None:
        return IntentResult(
            intent=TradeIntentOut.model_validate(existing),
            risk=None,
            orders=[],
            accepted=existing.status == "APPROVED",
        )

    mode = settings.resolve_trading_mode().value
    intent = TradeIntent(
        intent_key=intent_key,
        symbol=payload.symbol,
        side=payload.side,
        position_side=payload.position_side,
        intent_type="ENTRY",
        order_type=payload.order_type,
        quantity=payload.quantity,
        notional_usd=payload.notional_usd,
        requested_leverage=payload.requested_leverage,
        entry_price=payload.entry_price,
        stop_loss=payload.stop_loss,
        take_profit=payload.take_profit,
        time_in_force=payload.time_in_force,
        confidence=payload.confidence,
        reason=payload.reason,
        evidence_refs=[],
        status="PENDING",
        expires_at=utcnow() + INTENT_TTL,
        mode=mode,
        user_id=user.id,
    )
    db.add(intent)
    await db.flush()

    evaluator = _load_risk_evaluator()
    if evaluator is None:
        intent.status = "BLOCKED"
        intent.rejection_code = "RISK_ENGINE_UNAVAILABLE"
        intent.rejection_detail = {
            "message": (
                "Risk evaluation is not wired in this deployment; the intent was "
                "recorded but not approved."
            )
        }
        await record_audit(
            db,
            actor=user.username,
            action="trading.intent.blocked",
            target=str(intent.id),
            after={"intent_key": intent_key, "reason": "risk_engine_unavailable"},
            request=request,
            ok=False,
        )
        record_system_event(
            db,
            category="trading",
            level="WARNING",
            message="Trade intent blocked: risk evaluation is unavailable.",
            data={"intent_id": str(intent.id), "symbol": intent.symbol},
        )
        await db.commit()
        raise _upstream_unavailable(
            "Risk evaluation is unavailable in this deployment. The trade intent was "
            "stored as BLOCKED and will not be executed."
        )

    decision = await evaluator(db, intent)
    if not isinstance(decision, RiskDecision):
        await db.rollback()
        raise _upstream_unavailable("Risk engine returned an invalid response.")

    intent.status = "APPROVED" if decision.approved else "REJECTED"
    if not decision.approved:
        codes = [str(code) for code in (decision.reason_codes or [])]
        intent.rejection_code = codes[0] if codes else "RISK_REJECTED"
        intent.rejection_detail = {
            "reason_codes": codes,
            "checked_limits": decision.checked_limits or {},
        }
    await record_audit(
        db,
        actor=user.username,
        action="trading.intent.evaluated",
        target=str(intent.id),
        after={"approved": decision.approved, "status": intent.status},
        request=request,
    )
    await db.commit()

    return IntentResult(
        intent=TradeIntentOut.model_validate(intent),
        risk=RiskDecisionOut.model_validate(decision),
        # Approval workflow by design: an intent clears the risk engine but
        # execution happens through the approved order flow / autopilot, not
        # inline (audit BUG-30 — documented so clients don't expect a fill).
        orders=[],
        accepted=bool(decision.approved),
    )


@router.get("/intents", response_model=TradeIntentList)
async def list_intents(
    db: DbSession,
    user: CurrentUser,
    symbol: Annotated[str | None, Query(max_length=32)] = None,
    status_filter: Annotated[str | None, Query(alias="status", max_length=24)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> TradeIntentList:
    stmt = select(TradeIntent)
    count_stmt = select(func.count()).select_from(TradeIntent)
    if symbol:
        stmt = stmt.where(TradeIntent.symbol == symbol.upper())
        count_stmt = count_stmt.where(TradeIntent.symbol == symbol.upper())
    if status_filter:
        stmt = stmt.where(TradeIntent.status == status_filter)
        count_stmt = count_stmt.where(TradeIntent.status == status_filter)
    stmt = scope_to_user(stmt, TradeIntent.user_id, user)
    count_stmt = scope_to_user(count_stmt, TradeIntent.user_id, user)

    total = int((await db.execute(count_stmt)).scalar_one())
    rows = (
        await db.execute(stmt.order_by(TradeIntent.created_at.desc()).limit(limit).offset(offset))
    ).scalars().all()
    return TradeIntentList(
        items=[TradeIntentOut.model_validate(row) for row in rows],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get("/orders", response_model=OrderList)
async def list_orders(
    db: DbSession,
    user: CurrentUser,
    symbol: Annotated[str | None, Query(max_length=32)] = None,
    status_filter: Annotated[str | None, Query(alias="status", max_length=24)] = None,
    mode: Annotated[str | None, Query(max_length=16)] = None,
    open_only: bool = False,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> OrderList:
    if open_only:
        if status_filter:
            raise AppError(ErrorCode.VALIDATION_ERROR, "Use either open_only or status.")
        items, total = await get_open_orders(
            db, user_id=user.id, mode=mode or "", symbol=symbol, limit=limit, offset=offset,
        )
        return OrderList(items=items, total=total, limit=limit, offset=offset)
    stmt = select(Order)
    count_stmt = select(func.count()).select_from(Order)
    if symbol:
        stmt = stmt.where(Order.symbol == symbol.upper())
        count_stmt = count_stmt.where(Order.symbol == symbol.upper())
    if status_filter:
        stmt = stmt.where(Order.status == status_filter)
        count_stmt = count_stmt.where(Order.status == status_filter)
    if mode:
        stmt = stmt.where(Order.mode == mode.upper())
        count_stmt = count_stmt.where(Order.mode == mode.upper())
    stmt = scope_to_user(stmt, Order.user_id, user)
    count_stmt = scope_to_user(count_stmt, Order.user_id, user)

    total = int((await db.execute(count_stmt)).scalar_one())
    rows = (
        await db.execute(stmt.order_by(Order.created_at.desc()).limit(limit).offset(offset))
    ).scalars().all()
    return OrderList(
        items=[OrderOut.model_validate(row) for row in rows],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get("/orders/{order_id}", response_model=OrderDetail)
async def get_order(
    order_id: uuid.UUID,
    db: DbSession,
    user: CurrentUser,
) -> OrderDetail:
    return await get_order_status(
        db, user_id=user.id, order_id=order_id, administrative_read=user.is_admin,
    )


@router.get("/fills", response_model=FillList)
async def list_fills(
    db: DbSession,
    user: CurrentUser,
    symbol: Annotated[str | None, Query(max_length=32)] = None,
    order_id: Annotated[uuid.UUID | None, Query()] = None,
    mode: TradingMode | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> FillList:
    items, total = await get_fills(
        db, user_id=user.id, mode=mode, symbol=symbol, order_id=order_id,
        limit=limit, offset=offset, administrative_read=user.is_admin,
    )
    return FillList(items=items, total=total, limit=limit, offset=offset)


@router.post("/orders/{order_id}/amend-preview", response_model=AmendOrderPreview)
async def amend_preview(
    order_id: uuid.UUID, payload: AmendOrderRequest, db: DbSession, user: CurrentUser,
) -> AmendOrderPreview:
    return await preview_order_amendment(
        db, user_id=user.id, order_id=order_id, price=payload.price, quantity=payload.quantity,
    )


@router.post("/orders/{order_id}/amend", response_model=AmendOrderResult)
async def execute_amendment(
    order_id: uuid.UUID, payload: ExecuteAmendOrderRequest,
    db: DbSession, settings: SettingsDep, user: CurrentUser,
) -> AmendOrderResult:
    return await amend_order(db, settings, user_id=user.id, order_id=order_id, payload=payload)


@router.post("/orders/{order_id}/cancel", status_code=202, response_model=CancelOrderResult)
async def cancel_order(
    order_id: uuid.UUID,
    payload: CancelOrderRequest,
    request: Request,
    db: DbSession,
    settings: SettingsDep,
    user: CurrentUser,
) -> CancelOrderResult:
    order = await cancel_account_order(
        db, settings, user_id=user.id, order_id=order_id, allow_operator_fallback=user.is_admin,
    )

    canceled = order.status == OrderState.CANCELED
    await record_audit(
        db,
        actor=user.username,
        action="trading.order.cancel_result",
        target=str(order_id),
        after={"reason": payload.reason, "status": order.status, "canceled": canceled},
        request=request,
        ok=canceled,
    )
    await db.commit()
    return CancelOrderResult(
        canceled=canceled,
        order_id=order.id,
        client_order_id=order.client_order_id,
        exchange_order_id=order.exchange_order_id,
        status=order.status,
        filled_quantity=order.filled_quantity,
        remaining_quantity=max(order.quantity - order.filled_quantity, 0),
    )
