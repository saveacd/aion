"""Trading usage of persisted strategy allocations, derived from the order ledger."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from sqlalchemy import Numeric, String, cast, func, select, true
from sqlalchemy.ext.asyncio import AsyncSession

from aion.exchange.venue import allocation_key, lock_strategy_budget_ledger, read_budget_ledger
from aion.execution.engine import pending_amendment_events
from aion.execution.state import TERMINAL_STATES
from aion.models.autopilot import LivePosition, PaperPosition, TradeOutcome
from aion.models.trading import Order, OrderEvent, RiskDecision, Strategy, StrategyVersion, TradeIntent

D = Decimal
ZERO = D("0")


@dataclass(frozen=True, slots=True)
class StrategyBudgetUsage:
    exposure: Decimal = ZERO
    realized_pnl: Decimal = ZERO
    verified: bool = True


def _price(value: object) -> Decimal | None:
    try:
        number = D(str(value))
    except InvalidOperation:
        return None
    return number if number.is_finite() and number > 0 else None


async def strategy_budget_usage(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    mode: str,
    strategy_id: uuid.UUID,
    symbol: str,
    replacing_order_id: uuid.UUID | None = None,
) -> StrategyBudgetUsage:
    """Read positions, unresolved orders, and amendments in one database snapshot."""
    position = PaperPosition if mode == "PAPER" else LivePosition
    intent_scope = (
        TradeIntent.user_id == user_id, TradeIntent.mode == mode,
        TradeIntent.strategy_id == strategy_id, TradeIntent.symbol == symbol,
    )
    # Explicitly accounted partial exits distinguish unbooked entry fills
    # from quantities that were closed after booking.
    reductions = (
        select(func.coalesce(func.sum(cast(OrderEvent.payload["quantity"].as_string(), Numeric)), ZERO))
        .join(Order, OrderEvent.order_id == Order.id)
        .where(
            Order.user_id == user_id, Order.mode == mode, Order.purpose == "EXIT",
            OrderEvent.event_type == "EXIT_FILL_ACCOUNTED",
            OrderEvent.payload["position_id"].as_string() == cast(position.id, String),
        )
        .correlate(position)
        .scalar_subquery()
    )
    position_scope = [position.user_id == user_id, position.symbol == symbol]
    if mode != "PAPER":
        position_scope.append(LivePosition.mode == mode)
    positions = (
        select(
            position.entry_order_id.label("order_id"),
            func.sum(position.quantity * position.entry_price)
            .filter(position.status == "OPEN").label("open_notional"),
            func.sum(reductions).filter(position.status == "OPEN").label("reduced_quantity"),
        )
        .select_from(position)
        .join(TradeIntent, position.intent_id == TradeIntent.id)
        .where(*intent_scope, *position_scope)
        .group_by(position.entry_order_id)
        .cte("strategy_budget_positions")
    )
    position_total = select(func.coalesce(func.sum(positions.c.open_notional), ZERO)).scalar_subquery()
    realized = (
        select(func.coalesce(func.sum(TradeOutcome.pnl_usd), ZERO))
        .join(TradeIntent, TradeOutcome.intent_id == TradeIntent.id)
        .where(
            *intent_scope, TradeOutcome.user_id == user_id,
            TradeOutcome.closed_at >= func.date_trunc("day", func.now(), "UTC"),
        ).scalar_subquery()
    )
    if mode != "PAPER":
        # A full close already writes TradeOutcome. Only incremental reductions
        # are kept here so the final leg is not counted twice.
        partials = (
            select(func.coalesce(func.sum(cast(OrderEvent.payload["partial_realized_pnl"].as_string(), Numeric)), ZERO))
            .join(Order, OrderEvent.order_id == Order.id)
            .join(LivePosition, OrderEvent.payload["position_id"].as_string() == cast(LivePosition.id, String))
            .join(TradeIntent, LivePosition.intent_id == TradeIntent.id)
            .where(
                *intent_scope, Order.user_id == user_id, Order.mode == mode,
                LivePosition.user_id == user_id, LivePosition.mode == mode,
                OrderEvent.event_type == "EXIT_FILL_ACCOUNTED",
                OrderEvent.created_at >= func.date_trunc("day", func.now(), "UTC"),
            ).scalar_subquery()
        )
        realized = realized + partials

    pending_amendment = (
        pending_amendment_events()
        .with_only_columns(OrderEvent.payload)
        .where(OrderEvent.order_id == Order.id)
        .order_by(OrderEvent.created_at.desc(), OrderEvent.id.desc())
        .limit(1)
        .scalar_subquery()
    )
    submit_price = (
        select(OrderEvent.payload["reference_price"].as_string())
        .where(OrderEvent.order_id == Order.id, OrderEvent.event_type == "SUBMIT_REQUEST")
        .order_by(OrderEvent.created_at.desc(), OrderEvent.id.desc())
        .limit(1)
        .scalar_subquery()
    )
    orders = (
        select(
            Order.id, Order.status, Order.quantity, Order.filled_quantity, Order.price, Order.avg_fill_price,
            TradeIntent.entry_price, TradeIntent.notional_usd, RiskDecision.checked_limits,
            positions.c.order_id.label("booked_order_id"), positions.c.open_notional, positions.c.reduced_quantity,
            pending_amendment.label("amendment"), submit_price.label("reference_price"),
        )
        .join(TradeIntent, Order.intent_id == TradeIntent.id)
        .outerjoin(RiskDecision, Order.risk_decision_id == RiskDecision.id)
        .outerjoin(positions, positions.c.order_id == Order.id)
        .where(
            *intent_scope, Order.user_id == user_id, Order.mode == mode, Order.symbol == symbol,
            Order.purpose == "ENTRY",
            (~Order.status.in_(TERMINAL_STATES)) | (
                (Order.filled_quantity > 0) & (
                    positions.c.order_id.is_(None) | positions.c.open_notional.is_not(None)
                )
            ),
        )
        .subquery()
    )
    rows = (
        await db.execute(
            select(position_total.label("position_total"), realized.label("realized"), *orders.c)
            .select_from(select(1).subquery())
            .outerjoin(orders, true())
        )
    ).all()
    exposure = D(rows[0].position_total)
    verified = True
    for row in rows:
        if row.id is None:
            continue
        filled = D(row.filled_quantity)
        remaining = max(ZERO, D(row.quantity) - filled)
        unit_price = _price(row.price) or _price(row.reference_price) or _price(row.entry_price)
        if unit_price is None and row.quantity > 0:
            reported = _price((row.checked_limits or {}).get("requested_notional_usd"))
            requested = _price(row.notional_usd)
            if reported or requested:
                unit_price = (reported or requested) / D(row.quantity)
        unclosed_fill = max(ZERO, filled - D(row.reduced_quantity or 0))
        if unclosed_fill > 0 and (row.booked_order_id is None or row.open_notional is not None):
            fill_price = _price(row.avg_fill_price) or unit_price
            if fill_price is None:
                verified = False
            else:
                exposure += max(ZERO, unclosed_fill * fill_price - D(row.open_notional or 0))
        if row.status in TERMINAL_STATES or row.id == replacing_order_id:
            continue
        if remaining > 0 and unit_price is None:
            verified = False
            continue
        outstanding = remaining * (unit_price or ZERO)
        if row.amendment is not None:
            new_price = _price(row.amendment.get("price"))
            new_quantity = _price(row.amendment.get("quantity"))
            if new_price is None or new_quantity is None:
                verified = False
                continue
            outstanding = max(outstanding, max(ZERO, new_quantity - filled) * new_price)
        exposure += outstanding
    return StrategyBudgetUsage(exposure=exposure, realized_pnl=D(rows[0].realized), verified=verified)


async def _live_symbol_assigned_to_another_strategy(db: AsyncSession, intent: TradeIntent) -> bool:
    unmatched_position = select(LivePosition.id).where(LivePosition.entry_order_id == Order.id).exists()
    held = (
        select(LivePosition.id)
        .outerjoin(TradeIntent, LivePosition.intent_id == TradeIntent.id)
        .where(
            LivePosition.user_id == intent.user_id, LivePosition.mode == intent.mode,
            LivePosition.symbol == intent.symbol, LivePosition.status == "OPEN",
            TradeIntent.strategy_id.is_distinct_from(intent.strategy_id),
        ).exists()
    )
    pending = (
        select(Order.id)
        .outerjoin(TradeIntent, Order.intent_id == TradeIntent.id)
        .where(
            Order.user_id == intent.user_id, Order.mode == intent.mode,
            Order.symbol == intent.symbol, Order.purpose == "ENTRY",
            TradeIntent.strategy_id.is_distinct_from(intent.strategy_id),
            (~Order.status.in_(TERMINAL_STATES)) | ((Order.filled_quantity > 0) & ~unmatched_position),
        ).exists()
    )
    return bool(await db.scalar(select(held | pending)))


async def entry_strategy_rejection(
    db: AsyncSession, intent: TradeIntent, proposed: Decimal, *, replacing_order_id: uuid.UUID | None = None,
) -> str | None:
    """Serialize an agent's new exposure against strategy transitions and allocation changes."""
    strategy_id = getattr(intent, "strategy_id", None)
    pinned = getattr(intent, "strategy_version_id", None)
    agent_selected = getattr(intent, "run_id", None) is not None or str(getattr(intent, "intent_key", "")).startswith("auto-")
    if strategy_id is not None and (agent_selected or pinned is not None):
        row = (await db.execute(
            select(Strategy.user_id, Strategy.state, Strategy.active_version_id)
            .where(Strategy.id == strategy_id).with_for_update(read=True)
        )).one_or_none()
        if row is None or row.user_id not in (None, intent.user_id) or row.state in {"RETIRED", "SUSPENDED"}:
            return "STRATEGY_UNAVAILABLE"
        if row.active_version_id != pinned:
            return "STRATEGY_VERSION_CHANGED"
        if intent.mode != "PAPER":
            if row.user_id != intent.user_id or row.state != "ACTIVE" or pinned is None:
                return "STRATEGY_NOT_APPROVED"
            approved = await db.scalar(select(StrategyVersion.is_approved).where(
                StrategyVersion.id == pinned, StrategyVersion.strategy_id == strategy_id,
            ))
            if not approved:
                return "STRATEGY_NOT_APPROVED"
    return await entry_budget_rejection(db, intent, proposed, replacing_order_id=replacing_order_id)


async def entry_budget_rejection(
    db: AsyncSession,
    intent: TradeIntent,
    proposed: Decimal,
    *,
    replacing_order_id: uuid.UUID | None = None,
) -> str | None:
    """Hold the plan lock until the caller durably writes the order or amendment."""
    if getattr(intent, "strategy_id", None) is None or intent.user_id is None or intent.intent_type != "ENTRY":
        return None
    row = await lock_strategy_budget_ledger(db, intent.user_id, intent.mode)
    if row is None:
        return None
    try:
        ledger = read_budget_ledger(row.value)
    except ValueError:
        return "STRATEGY_BUDGET_USAGE_UNVERIFIED"
    allocation = ledger.get(allocation_key(str(intent.strategy_id), "binance_usdm", intent.symbol))
    if allocation is None:
        return "STRATEGY_BUDGET_NOT_ALLOCATED"
    if intent.mode != "PAPER" and await _live_symbol_assigned_to_another_strategy(db, intent):
        return "STRATEGY_BUDGET_NETTED_SYMBOL_IN_USE"
    usage = await strategy_budget_usage(
        db, user_id=intent.user_id, mode=intent.mode, strategy_id=intent.strategy_id, symbol=intent.symbol,
        replacing_order_id=replacing_order_id,
    )
    if not usage.verified or not proposed.is_finite() or proposed <= 0:
        return "STRATEGY_BUDGET_USAGE_UNVERIFIED"
    # Legacy quotas omitted the occupied portion. Keep that interpretation
    # restrictive until the user creates a new plan from reconciled positions.
    ceiling = D(allocation.get("exposure_limit_usd", allocation["granted_exposure_usd"]))
    if usage.exposure + proposed > ceiling:
        return "STRATEGY_BUDGET_EXPOSURE_EXCEEDED"
    daily_limit = D(allocation["daily_loss_budget_usd"])
    if daily_limit <= 0 or -usage.realized_pnl >= daily_limit:
        return "STRATEGY_BUDGET_DAILY_LOSS_EXCEEDED"
    return None
