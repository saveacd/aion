"""真实交易所执行与持仓托管（TESTNET / MAINNET）。

职责：
* 用用户自己保存在服务端的 Binance API Key 下单（密钥永不下发到客户端）；
* 成交后立刻在交易所挂上止损 STOP_MARKET 与止盈 TAKE_PROFIT_MARKET；
* 服务端每轮巡检持仓与保护单：缺失补挂、触发平仓、超时平仓；
* 把账户/持仓快照写入数据库，并把已平仓结果写入学习闭环。

安全边界：
* 只有用户在自动代理中显式选择 TESTNET/MAINNET 且开启自动执行时才会真实下单；
* 主网还需要服务端 ``AION_MAINNET_ENABLED`` 与用户 TOTP；
* 所有订单先落库再发送（ExecutionEngine 负责幂等与状态机）；
* 任何未确认的成交都不会被当作成功。
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import logging
import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aion.core.config import Settings, TradingMode, get_settings
from aion.core.crypto import SecretBox
from aion.core.errors import AppError, ErrorCode
from aion.core.redis import distributed_lock
from aion.exchange.client import MAINNET_BASE_URL, TESTNET_BASE_URL, BinanceFuturesClient
from aion.exchange.errors import (
    BinanceAPIError,
    ExchangeError,
    ExchangeNetworkError,
    ExchangeTimeout,
)
from aion.exchange.orders import OrderAck
from aion.exchange.symbols import SymbolRuleError, SymbolRules
from aion.execution.engine import ExecutionEngine
from aion.execution.reconcile import reconcile
from aion.execution.state import TERMINAL_STATES, OrderState, can_transition, from_exchange_status
from aion.models import (
    AccountSnapshot,
    AgentMessage,
    AgentRun,
    AutopilotConfig,
    ExchangeAccount,
    Fill,
    LivePosition,
    Order,
    OrderEvent,
    PositionSnapshot,
    RiskDecision,
    Strategy,
    TradeIntent,
    TradeOutcome,
    TradingControlState,
)
from aion.models.base import utcnow
from aion.risk.service import evaluate_exit_intent
from aion.services.events import publish_event
from aion.services.notifications import notify

logger = logging.getLogger(__name__)

D = Decimal
D0 = D("0")
LIVE_MODES = ("TESTNET", "MAINNET")
_RECONCILE_LOCK = asyncio.Lock()
_RULES_CACHE: dict[tuple[str, str], tuple[SymbolRules, float]] = {}
_RULES_TTL_SECONDS = 3600.0


def _now_ts() -> float:
    return dt.datetime.now(dt.UTC).timestamp()


async def agent_controls_block(db: AsyncSession) -> str | None:
    control = await db.get(TradingControlState, 1, populate_existing=True)
    if control is None:
        return None
    if control.emergency_stop:
        return "EMERGENCY_STOP"
    if control.pause_ai:
        return "AI_PAUSED"
    if control.stop_new_trades:
        return "STOP_NEW_TRADES"
    return None


async def agent_mutation_block(
    db: AsyncSession, settings: Settings, *, user_id: uuid.UUID, mode: str, symbol: str,
) -> str | None:
    if mode not in LIVE_MODES or (mode == "MAINNET" and not settings.mainnet_enabled):
        return "TRADING_MODE_UNAVAILABLE"
    config = await db.get(AutopilotConfig, user_id, populate_existing=True)
    if (
        config is None or not config.enabled or not config.auto_execute or config.live_authorized_at is None
        or config.execution_mode != mode or symbol not in {s.upper() for s in config.symbols or []}
    ):
        return "LIVE_AUTHORIZATION_REQUIRED"
    return await agent_controls_block(db)


async def resolve_live_client(
    db: AsyncSession, settings: Settings, user_id: uuid.UUID, mode: str,
    *, allow_operator_fallback: bool = True,
) -> BinanceFuturesClient | None:
    """Return a signed client for this user/mode, or None when unavailable."""
    if mode not in LIVE_MODES:
        return None
    row = (
        await db.execute(
            select(ExchangeAccount).where(
                ExchangeAccount.user_id == user_id,
                ExchangeAccount.exchange == "binance",
                ExchangeAccount.mode == mode,
                ExchangeAccount.is_active.is_(True),
            )
        )
    ).scalar_one_or_none()

    api_key = api_secret = ""
    if row is not None and row.api_key_enc and row.api_secret_enc:
        box = SecretBox(settings)
        api_key = box.try_decrypt(row.api_key_enc) or ""
        api_secret = box.try_decrypt(row.api_secret_enc) or ""

    if allow_operator_fallback and not (api_key and api_secret):
        # Single-tenant deployments may configure the operator key in env. Only
        # use it when the deployment itself is in that exact mode.
        active = settings.resolve_trading_mode().value
        if active == mode:
            api_key, api_secret = settings.binance_credentials(TradingMode(mode))
            api_key, api_secret = api_key or "", api_secret or ""

    if not api_key or not api_secret:
        return None

    base_url = MAINNET_BASE_URL if mode == "MAINNET" else TESTNET_BASE_URL
    return BinanceFuturesClient(
        api_key=api_key,
        api_secret=api_secret,
        base_url=base_url,
        timeout=settings.binance_request_timeout_seconds,
        recv_window=settings.binance_recv_window_ms,
    )


async def _rules(client: BinanceFuturesClient, symbol: str) -> SymbolRules:
    # Cache per (environment, symbol): TESTNET and MAINNET filters differ.
    cache_key = (client._base_url, symbol)  # noqa: SLF001 - same-package use
    cached = _RULES_CACHE.get(cache_key)
    if cached is not None and _now_ts() - cached[1] < _RULES_TTL_SECONDS:
        return cached[0]
    info = await client.exchange_info()
    rules = info.symbols.get(symbol)
    if rules is None:
        raise ValueError(f"交易所未返回 {symbol} 的交易规则")
    _RULES_CACHE[cache_key] = (rules, _now_ts())
    return rules


def _exit_side(position_side: str) -> str:
    return "SELL" if position_side.upper() == "LONG" else "BUY"


async def _daily_realized_pnl(
    db: Any, user_id: uuid.UUID, mode: str
) -> Decimal:
    """Sum today's recorded realized PnL (UTC day) for this user and mode."""
    day_start = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    total = await db.scalar(
        select(func.coalesce(func.sum(Fill.realized_pnl), D0)).where(
            Fill.traded_at >= day_start,
            Fill.order_id.in_(
                select(Order.id).where(Order.user_id == user_id, Order.mode == mode)
            ),
        )
    )
    return D(total) if total is not None else D0


async def _with_position_side_fallback(call: Any, position_side: str, **kwargs: Any) -> Any:
    """Hedge mode wants LONG/SHORT; one-way mode wants BOTH. Try both."""
    last: Exception | None = None
    for side in (position_side, "BOTH"):
        try:
            return await call(position_side=side, **kwargs)
        except BinanceAPIError as exc:
            last = exc
            if exc.retryable or exc.code not in (-4061, -4059, -1106):
                raise
    raise last  # type: ignore[misc]


@dataclass(frozen=True, slots=True)
class AgentProtectionRequest:
    run_id: uuid.UUID
    settings: Settings
    repair: bool
    adjustment_leg: str | None = None
    trigger_price: Decimal | None = None


async def _agent_protection_risk(
    db: AsyncSession, position: LivePosition, request: AgentProtectionRequest,
) -> RiskDecision:
    run = await db.get(AgentRun, request.run_id, with_for_update=True)
    if (
        run is None or run.user_id != position.user_id or run.mode != position.mode
        or run.symbol != position.symbol or run.trigger != "autopilot"
    ):
        raise AppError(ErrorCode.NOT_FOUND, "Position not found.")
    key = f"agent-protection-{run.id}"
    intent = await db.scalar(select(TradeIntent).where(TradeIntent.intent_key == key))
    position_ref = f"position:{position.id}"
    if intent is None:
        intent = TradeIntent(
            intent_key=key, run_id=run.id, user_id=position.user_id, mode=position.mode,
            symbol=position.symbol, side=_exit_side(position.position_side), position_side=position.position_side,
            intent_type="REDUCE", order_type="STOP_MARKET", quantity=position.quantity, entry_price=position.entry_price,
            evidence_refs=[position_ref], expires_at=utcnow() + dt.timedelta(minutes=5),
        )
        db.add(intent)
        await db.flush()
        decision = await evaluate_exit_intent(db, request.settings, intent)
        run.intent_id = intent.id
        intent.status = "APPROVED" if decision.approved else "REJECTED"
        if not decision.approved:
            intent.rejection_code = decision.reason_codes[0]
            intent.rejection_detail = {"reason_codes": decision.reason_codes}
            await db.commit()
    else:
        if intent.evidence_refs != [position_ref]:
            raise AppError(ErrorCode.CONFLICT, "Protection request belongs to another position.")
        if intent.status != "REJECTED" and intent.expires_at <= utcnow():
            raise AppError(
                ErrorCode.CONFLICT, "Protection request expired.", details={"reason_codes": ["INTENT_EXPIRED"]},
            )
        decision = await db.scalar(select(RiskDecision).where(RiskDecision.intent_id == intent.id))
    if decision is None or not decision.approved:
        raise AppError(
            ErrorCode.RISK_REJECTED, "Protection risk decision refused.",
            details={"reason_codes": decision.reason_codes if decision is not None else ["RISK_DECISION_UNAVAILABLE"]},
        )
    return decision


async def _pending_protection(
    db: AsyncSession, position: LivePosition, label: str,
) -> tuple[Order, OrderEvent] | None:
    result = select(OrderEvent.id).where(
        OrderEvent.order_id == Order.id, OrderEvent.event_type == "PROTECTION_RESULT",
    ).correlate(Order).exists()
    claim = (await db.execute(
        select(Order, OrderEvent).join(OrderEvent).where(
            Order.user_id == position.user_id, Order.mode == position.mode,
            Order.symbol == position.symbol, Order.position_side == position.position_side,
            Order.purpose == "PROTECTIVE", OrderEvent.event_type == "PROTECTION_REQUEST",
            OrderEvent.payload["position_id"].as_string() == str(position.id),
            OrderEvent.payload["label"].as_string() == label, ~result,
        ).order_by(Order.created_at.desc(), Order.id.desc()).limit(1)
    )).first()
    return (claim[0], claim[1]) if claim is not None else None


async def _query_protection(
    client: BinanceFuturesClient, symbol: str, *, order_id: str | None = None,
    client_order_id: str | None = None, transport: str | None = None,
) -> OrderAck | None:
    try:
        query = client.query_algo_order if transport == "algo" else client.query_order
        return await query(symbol=symbol, order_id=order_id, client_order_id=client_order_id)
    except (BinanceAPIError, ExchangeNetworkError, ExchangeTimeout):
        return None


async def _confirm_protection(
    db: AsyncSession, position: LivePosition, order: Order, ack: OrderAck | None,
    *, rejected: int | str | None = None, request: dict[str, Any] | None = None,
) -> OrderState | None:
    await db.refresh(order, with_for_update=True)
    previous = OrderState(order.status)
    target = OrderState.UNKNOWN
    if rejected is not None:
        target = OrderState.REJECTED
    elif (
        ack is not None and ack.order_id and ack.client_order_id == order.client_order_id
        and (request is None or ack.order_id != request.get("replaces_order_id"))
        and ack.symbol == order.symbol and ack.side == order.side and ack.order_type == order.order_type
        and (order.exchange_order_id is None or order.exchange_order_id == ack.order_id)
        and ack.position_side in (order.position_side, "BOTH") and ack.stop_price == order.stop_price
        and (ack.close_position or ack.reduce_only)
    ):
        reported = from_exchange_status(ack.status)
        if reported in TERMINAL_STATES or _matches_protection(
            ack, symbol=order.symbol, position_side=order.position_side, quantity=D(position.quantity),
            order_types=frozenset({order.order_type}), trigger_price=order.stop_price,
        ):
            target = reported
            order.exchange_order_id = ack.order_id
    if target is not previous and not can_transition(previous, target):
        return None
    if rejected is not None:
        order.error_code = str(rejected)
    order.status = target.value
    order.last_exchange_response = {"source": "protection_confirmation", "status": order.status}
    if target is OrderState.UNKNOWN:
        return None
    if target in TERMINAL_STATES:
        order.terminal_at = order.terminal_at or utcnow()
    old_id = request.get("replaces_order_id") if request else None
    if old_id and order.exchange_order_id and target in {
        OrderState.ACKNOWLEDGED, OrderState.PARTIALLY_FILLED, OrderState.FILLED,
    }:
        label = request["label"]
        if label == "sl":
            position.stop_loss = order.stop_price
            position.sl_order_id = order.exchange_order_id
        else:
            position.take_profit = order.stop_price
            position.tp_order_id = order.exchange_order_id
        db.add(OrderEvent(
            order_id=order.id, event_type="PROTECTION_HANDOFF", to_status=order.status,
            payload={"position_id": str(position.id), "label": label, "old_order_id": old_id},
        ))
    db.add(OrderEvent(
        order_id=order.id, event_type="PROTECTION_RESULT", from_status=previous.value,
        to_status=order.status, payload={"exchange_order_id": order.exchange_order_id, "error_code": order.error_code},
    ))
    return target


async def _submit_protection(
    client: BinanceFuturesClient, db: AsyncSession, position: LivePosition, *,
    order_type: str, trigger_price: Decimal, label: str, agent_request: AgentProtectionRequest | None = None,
    replaces_order_id: str | None = None,
) -> tuple[Order, OrderState | None]:
    decision = None
    if agent_request is not None:
        blocked = await agent_mutation_block(
            db, agent_request.settings, user_id=position.user_id, mode=position.mode, symbol=position.symbol,
        )
        if blocked:
            raise AppError(ErrorCode.SAFETY_LOCK, "Agent protection blocked.", details={"reason_codes": [blocked]})
        live = _matching_live_position(
            await client.positions(symbol=position.symbol), position.symbol, position.position_side,
        )
        if live is None or D(live.abs_quantity) != D(position.quantity):
            raise AppError(
                ErrorCode.CONFLICT, "Managed position differs from the exchange.",
                details={"reason_codes": ["POSITION_RECONCILIATION_REQUIRED"]},
            )
        decision = await _agent_protection_risk(db, position, agent_request)
    order = Order(
        client_order_id=f"aion-{label}-{position.id.hex[:20]}-{uuid.uuid4().hex[:6]}",
        user_id=position.user_id, mode=position.mode, intent_id=decision.intent_id if decision else position.intent_id,
        risk_decision_id=decision.id if decision else None,
        symbol=position.symbol, side=_exit_side(position.position_side), position_side=position.position_side,
        order_type=order_type, purpose="PROTECTIVE", reduce_only=True,
        quantity=D0, stop_price=trigger_price, trigger_direction="CONTRACT_PRICE",
        status=OrderState.SUBMITTED.value, time_in_force="GTC", submit_attempts=1, submitted_at=utcnow(),
    )
    db.add(order)
    await db.flush()
    payload = {"position_id": str(position.id), "label": label, "transport": "algo"}
    if agent_request is not None:
        payload["run_id"] = str(agent_request.run_id)
    if replaces_order_id is not None:
        payload["replaces_order_id"] = replaces_order_id
    db.add(OrderEvent(
        order_id=order.id, event_type="PROTECTION_REQUEST", to_status=order.status,
        payload=payload,
    ))
    position.protection_status = "UNKNOWN"
    position.last_error = "保护单待交易所确认。"
    await db.commit()
    await db.refresh(position, with_for_update=True)
    if position.status != "OPEN":
        return order, None
    resolved = await db.scalar(select(OrderEvent.to_status).where(
        OrderEvent.order_id == order.id, OrderEvent.event_type == "PROTECTION_RESULT",
    ).limit(1))
    if resolved is not None:
        await db.refresh(order)
        return order, OrderState(resolved)
    if agent_request is not None:
        blocked = await agent_mutation_block(
            db, agent_request.settings, user_id=position.user_id, mode=position.mode, symbol=position.symbol,
        )
        if blocked:
            return order, await _confirm_protection(db, position, order, None, rejected=blocked)

    ack = None
    try:
        ack = await _with_position_side_fallback(
            client.new_order, order.position_side, symbol=order.symbol, side=order.side,
            order_type=order.order_type, close_position=True, stop_price=order.stop_price,
            working_type=order.trigger_direction, client_order_id=order.client_order_id,
        )
    except (ExchangeNetworkError, ExchangeTimeout):
        pass
    except BinanceAPIError as exc:
        if not exc.retryable and exc.code is not None:
            return order, await _confirm_protection(db, position, order, None, rejected=exc.code)
    if ack is None:
        ack = await _query_protection(client, order.symbol, client_order_id=order.client_order_id, transport="algo")
    return order, await _confirm_protection(db, position, order, ack, request=payload)


STOP_TYPES = frozenset({"STOP", "STOP_MARKET"})
TAKE_PROFIT_TYPES = frozenset({"TAKE_PROFIT", "TAKE_PROFIT_MARKET"})


def _matches_protection(
    order: OrderAck,
    *,
    symbol: str,
    position_side: str,
    quantity: Decimal,
    order_types: frozenset[str],
    trigger_price: Decimal | None = None,
) -> bool:
    return (
        order.symbol == symbol
        and order.order_type.upper() in order_types
        and order.status.upper() in {"NEW", "PARTIALLY_FILLED"}
        and order.side.upper() == _exit_side(position_side)
        and order.position_side in (position_side, "BOTH")
        and (trigger_price is None or order.stop_price == trigger_price)
        and (order.close_position or (order.reduce_only and order.remaining_qty >= quantity > D0))
    )


async def _verify_stored_protection(
    client: BinanceFuturesClient, db: AsyncSession, position: LivePosition, order_id: str,
) -> tuple[OrderAck | None, OrderState | None]:
    stored = await db.scalar(select(Order).where(
        Order.user_id == position.user_id, Order.mode == position.mode, Order.symbol == position.symbol,
        Order.purpose == "PROTECTIVE",
        (Order.exchange_order_id == order_id) | (Order.client_order_id == order_id),
    ).limit(1))
    if stored is not None and stored.status in TERMINAL_STATES:
        return None, OrderState(stored.status)
    ack = await _query_protection(client, position.symbol, order_id=order_id)
    if ack is None or ack.order_id != order_id:
        return None, None
    status = from_exchange_status(ack.status)
    if stored is not None:
        await db.refresh(stored, with_for_update=True)
        if stored.status in TERMINAL_STATES:
            return None, OrderState(stored.status)
        if can_transition(stored.status, status):
            stored.status = status.value
            if status in TERMINAL_STATES:
                stored.terminal_at = utcnow()
    return ack, status


async def pending_protection_handoffs(
    db: AsyncSession, position: LivePosition,
) -> list[tuple[Order, OrderEvent]]:
    done = select(OrderEvent.id).where(
        OrderEvent.order_id == Order.id, OrderEvent.event_type == "PROTECTION_HANDOFF_DONE",
    ).correlate(Order).exists()
    rows = await db.execute(select(Order, OrderEvent).join(OrderEvent).where(
        Order.user_id == position.user_id, Order.mode == position.mode, Order.symbol == position.symbol,
        OrderEvent.event_type == "PROTECTION_HANDOFF",
        OrderEvent.payload["position_id"].as_string() == str(position.id), ~done,
    ))
    return [(order, event) for order, event in rows]


async def _replacement_is_active(
    client: BinanceFuturesClient, position: LivePosition, order: Order, label: str,
) -> bool:
    current_id = position.sl_order_id if label == "sl" else position.tp_order_id
    if not current_id or current_id != order.exchange_order_id:
        return False
    ack = await _query_protection(client, position.symbol, order_id=current_id)
    return bool(
        ack is not None and ack.order_id == current_id and ack.client_order_id == order.client_order_id
        and _matches_protection(
            ack, symbol=position.symbol, position_side=position.position_side, quantity=D(position.quantity),
            order_types=frozenset({order.order_type}), trigger_price=order.stop_price,
        )
    )


async def _resume_protection_handoffs(
    client: BinanceFuturesClient, db: AsyncSession, position: LivePosition, settings: Settings,
) -> None:
    for order, handoff in await pending_protection_handoffs(db, position):
        old_id = handoff.payload["old_order_id"]
        label = handoff.payload["label"]
        if old_id == order.exchange_order_id:
            continue
        old, state = await _verify_stored_protection(client, db, position, old_id)
        if state in {OrderState.CANCELED, OrderState.EXPIRED, OrderState.REJECTED}:
            db.add(OrderEvent(order_id=order.id, event_type="PROTECTION_HANDOFF_DONE", payload={"old_order_id": old_id}))
            continue
        if old is None or not _matches_protection(
            old, symbol=position.symbol, position_side=position.position_side, quantity=D(position.quantity),
            order_types=STOP_TYPES if label == "sl" else TAKE_PROFIT_TYPES,
        ):
            continue
        sent = await db.scalar(select(OrderEvent.id).where(
            OrderEvent.order_id == order.id, OrderEvent.event_type == "PROTECTION_HANDOFF_CANCEL",
            OrderEvent.payload["aborted"].as_boolean().is_(False),
        ).limit(1))
        if sent is not None or order.exchange_order_id is None:
            continue
        if await agent_mutation_block(db, settings, user_id=position.user_id, mode=position.mode, symbol=position.symbol):
            continue
        if not await _replacement_is_active(client, position, order, label):
            continue
        attempt = OrderEvent(
            order_id=order.id, event_type="PROTECTION_HANDOFF_CANCEL",
            payload={"old_order_id": old_id, "aborted": False},
        )
        db.add(attempt)
        await db.commit()
        await db.refresh(position, with_for_update=True)
        blocked = await agent_mutation_block(
            db, settings, user_id=position.user_id, mode=position.mode, symbol=position.symbol,
        )
        if position.status != "OPEN" or blocked or not await _replacement_is_active(client, position, order, label):
            attempt.payload = {**attempt.payload, "aborted": True}
            continue
        try:
            receipt = await client.cancel_order(symbol=position.symbol, order_id=old_id)
        except (BinanceAPIError, ExchangeNetworkError):
            continue
        if receipt is not None and receipt.order_id == old_id and receipt.status == "CANCELED":
            await db.execute(update(Order).where(
                Order.user_id == position.user_id, Order.mode == position.mode, Order.symbol == position.symbol,
                Order.exchange_order_id == old_id, Order.purpose == "PROTECTIVE", Order.status.not_in(TERMINAL_STATES),
            ).values(status=OrderState.CANCELED.value, terminal_at=utcnow()))
            db.add(OrderEvent(order_id=order.id, event_type="PROTECTION_HANDOFF_DONE", payload={"old_order_id": old_id}))


async def _adjust_protection(
    client: BinanceFuturesClient, db: AsyncSession, position: LivePosition, request: AgentProtectionRequest,
) -> None:
    label, desired = request.adjustment_leg, request.trigger_price
    if label not in {"sl", "tp"} or desired is None:
        raise AppError(ErrorCode.VALIDATION_ERROR, "A protection trigger is required.")
    previous = (await db.execute(select(Order, OrderEvent).join(OrderEvent).where(
        Order.user_id == position.user_id, Order.mode == position.mode, Order.symbol == position.symbol,
        OrderEvent.event_type == "PROTECTION_REQUEST",
        OrderEvent.payload["run_id"].as_string() == str(request.run_id),
    ).limit(1))).first()
    if previous is not None:
        order, claim = previous
        if (
            claim.payload.get("position_id") != str(position.id) or claim.payload.get("label") != label
            or not claim.payload.get("replaces_order_id") or order.stop_price != desired
        ):
            raise AppError(ErrorCode.CONFLICT, "Protection request already used.",
                           details={"reason_codes": ["PROTECTION_REQUEST_CONFLICT"]})
        await _ensure_protection_in_session(client, db, position, recover_only=True, agent_request=None)
        return

    if await _pending_protection(db, position, label) or await pending_protection_handoffs(db, position):
        raise AppError(ErrorCode.CONFLICT, "Another protection change is pending.",
                       details={"reason_codes": ["PROTECTION_CHANGE_PENDING"]})
    if label == "sl":
        old_price, old_id, types, order_type = position.stop_loss, position.sl_order_id, STOP_TYPES, "STOP_MARKET"
    else:
        old_price, old_id, types, order_type = (
            position.take_profit, position.tp_order_id, TAKE_PROFIT_TYPES, "TAKE_PROFIT_MARKET",
        )
    if old_price is None or old_id is None:
        raise AppError(ErrorCode.CONFLICT, "An active protection order is required.",
                       details={"reason_codes": ["PROTECTION_CURRENT_UNCONFIRMED"]})
    is_long = position.position_side == "LONG"
    if label == "sl" and ((is_long and desired < old_price) or (not is_long and desired > old_price)):
        raise AppError(ErrorCode.RISK_REJECTED, "Stop loss would increase risk.",
                       details={"reason_codes": ["STOP_LOSS_WIDENS_RISK"]})
    if desired == old_price:
        return
    old = await _query_protection(client, position.symbol, order_id=old_id)
    if old is None or old.order_id != old_id or old.order_type != order_type or not _matches_protection(
        old, symbol=position.symbol, position_side=position.position_side, quantity=D(position.quantity),
        order_types=types, trigger_price=old_price,
    ):
        raise AppError(ErrorCode.CONFLICT, "Existing protection could not be verified.",
                       details={"reason_codes": ["PROTECTION_CURRENT_UNCONFIRMED"]})
    if old.raw.get("workingType", "CONTRACT_PRICE") != "CONTRACT_PRICE":
        raise AppError(ErrorCode.CONFLICT, "Protection uses a different price source.",
                       details={"reason_codes": ["PROTECTION_TRIGGER_SOURCE_MISMATCH"]})
    rules = await _rules(client, position.symbol)
    if rules.quantize_price(desired) != desired:
        raise AppError(ErrorCode.VALIDATION_ERROR, "Trigger price violates tick size.",
                       details={"reason_codes": ["INVALID_TRIGGER_TICK"]})
    ticker = await client.ticker_price(position.symbol)
    age = _now_ts() - ticker.time_ms / 1000 if ticker.time_ms is not None else None
    if ticker.symbol != position.symbol or ticker.price <= D0 or age is None or not -5 <= age <= request.settings.market_stale_seconds:
        raise AppError(ErrorCode.UPSTREAM_UNAVAILABLE, "Contract price unavailable.",
                       details={"reason_codes": ["MARKET_SNAPSHOT_UNAVAILABLE"]})
    expects_below = (label == "sl") == is_long
    if desired == ticker.price or (desired < ticker.price) != expects_below:
        raise AppError(ErrorCode.RISK_REJECTED, "Trigger lies on the wrong side of the contract price.",
                       details={"reason_codes": ["INVALID_TRIGGER_DIRECTION"]})
    await _submit_protection(
        client, db, position, order_type=order_type, trigger_price=desired, label=label, agent_request=request,
        replaces_order_id=old_id,
    )


async def ensure_protection(
    client: BinanceFuturesClient, session_factory: async_sessionmaker[AsyncSession],
    position_id: uuid.UUID, *, already_locked: bool = False, recover_only: bool = False,
    agent_request: AgentProtectionRequest | None = None,
) -> bool:
    """Verify or restore protection with the same position lock as managed exits."""
    lock = contextlib.nullcontext(True) if already_locked else distributed_lock(f"live-exit:{position_id}", wait_seconds=0)
    async with lock as acquired:
        if not acquired:
            return False
        async with session_factory() as db:
            position = await db.get(LivePosition, position_id, with_for_update=True)
            if position is None or position.status != "OPEN":
                return False
            if agent_request is not None:
                blocked = await agent_mutation_block(
                    db, agent_request.settings, user_id=position.user_id, mode=position.mode, symbol=position.symbol,
                )
                if blocked:
                    raise AppError(ErrorCode.SAFETY_LOCK, "Agent protection blocked.", details={"reason_codes": [blocked]})
                if (agent_request.repair or agent_request.adjustment_leg) and position.exit_order_id is not None:
                    raise AppError(
                        ErrorCode.CONFLICT, "A managed exit is pending.", details={"reason_codes": ["EXIT_IN_PROGRESS"]},
                    )
                if agent_request.adjustment_leg is not None:
                    await _adjust_protection(client, db, position, agent_request)
            await _ensure_protection_in_session(client, db, position, recover_only=recover_only, agent_request=agent_request)
            await db.commit()
            return True


async def _ensure_protection_in_session(
    client: BinanceFuturesClient, db: AsyncSession, position: LivePosition, *, recover_only: bool,
    agent_request: AgentProtectionRequest | None,
) -> None:
    if position.stop_loss is None and position.take_profit is None:
        if not recover_only:
            position.protection_status = "NONE"
        return
    open_orders = None
    if not recover_only:
        with contextlib.suppress(BinanceAPIError, ExchangeNetworkError, ExchangeTimeout):
            legacy = await client.open_orders(symbol=position.symbol)
            algo = await client.open_algo_orders(symbol=position.symbol)
            open_orders = legacy + algo

    expected = 0
    confirmed = 0
    invalid = []
    pending = []
    for label, configured, stored_id, order_types, placement_type in (
        ("sl", position.stop_loss, position.sl_order_id, STOP_TYPES, "STOP_MARKET"),
        ("tp", position.take_profit, position.tp_order_id, TAKE_PROFIT_TYPES, "TAKE_PROFIT_MARKET"),
    ):
        if configured is None:
            continue
        price = D(configured)
        pending_order = await _pending_protection(db, position, label)
        if recover_only and pending_order is None:
            continue
        expected += 1
        if pending_order is not None:
            claim, claim_event = pending_order
            transport = claim_event.payload.get("transport")
            ack = next((o for o in open_orders or [] if o.client_order_id == claim.client_order_id), None)
            if ack is None:
                ack = await _query_protection(
                    client, position.symbol, client_order_id=claim.client_order_id, transport=transport,
                )
            state = await _confirm_protection(db, position, claim, ack, request=claim_event.payload)
            if state is None:
                pending.append(label)
                continue
            if state in TERMINAL_STATES:
                if state is OrderState.FILLED and claim.exchange_order_id:
                    if label == "sl":
                        position.sl_order_id = claim.exchange_order_id
                    else:
                        position.tp_order_id = claim.exchange_order_id
                continue
            if claim_event.payload.get("replaces_order_id"):
                price = claim.stop_price
            candidates = [ack] if ack is not None else []
        else:
            if open_orders is None:
                pending.append(label)
                continue
            prefix = f"aion-{label}-{position.id.hex[:20]}"
            candidates = [
                order for order in open_orders
                if stored_id is not None and stored_id in (order.order_id, order.client_order_id)
                or order.client_order_id == prefix
                or (order.client_order_id or "").startswith(f"{prefix}-")
            ]
            if stored_id is not None and not any(stored_id in (o.order_id, o.client_order_id) for o in candidates):
                stored_ack, state = await _verify_stored_protection(client, db, position, stored_id)
                if state is None or state in {OrderState.UNKNOWN, OrderState.FILLED}:
                    pending.append(label)
                    continue
                if stored_ack is not None and state not in TERMINAL_STATES:
                    candidates.append(stored_ack)

        match = next((
            order for order in candidates
            if order.order_id and _matches_protection(
                order, symbol=position.symbol, position_side=position.position_side,
                quantity=D(position.quantity), order_types=order_types, trigger_price=price,
            )
        ), None)
        if match is not None:
            verified_id = match.order_id
        elif candidates:
            invalid.append(label)
            continue
        else:
            if agent_request is not None:
                if not agent_request.repair:
                    continue
                prior = await db.scalar(select(OrderEvent.id).where(
                    OrderEvent.event_type == "PROTECTION_REQUEST",
                    OrderEvent.payload["run_id"].as_string() == str(agent_request.run_id),
                    OrderEvent.payload["label"].as_string() == label,
                ).limit(1))
                if prior is not None:
                    continue
            order, state = await _submit_protection(
                client, db, position, order_type=placement_type, trigger_price=price, label=label,
                agent_request=agent_request,
            )
            if state is None:
                pending.append(label)
                continue
            if state is OrderState.FILLED and order.exchange_order_id:
                if label == "sl":
                    position.sl_order_id = order.exchange_order_id
                else:
                    position.tp_order_id = order.exchange_order_id
                continue
            verified_id = order.exchange_order_id if state not in TERMINAL_STATES else None
        if verified_id is not None:
            if label == "sl":
                position.sl_order_id = verified_id
            else:
                position.tp_order_id = verified_id
            confirmed += 1

    if recover_only or expected == 0:
        return
    if agent_request is None or agent_request.adjustment_leg is not None:
        await _resume_protection_handoffs(client, db, position, agent_request.settings if agent_request else get_settings())
    if confirmed == expected:
        position.protection_status = "ACTIVE"
        position.last_error = None
    elif confirmed:
        position.protection_status = "PARTIAL"
    else:
        position.protection_status = "UNKNOWN" if pending else "MISSING"
    if confirmed < expected:
        position.last_error = (
            f"保护单待确认：{', '.join(pending)}" if pending else
            f"保护单参数不匹配：{', '.join(invalid)}" if invalid else "保护单未能全部确认。"
        )


async def _recent_trades(
    client: BinanceFuturesClient, symbol: str, order_id: str | None,
    *, executed_qty: Decimal | None = None,
) -> tuple[Decimal | None, Decimal]:
    """(realized_pnl, commission) for one exchange order, when available."""
    try:
        trades = await client.user_trades(symbol=symbol, limit=50)
    except (BinanceAPIError, ExchangeNetworkError, ExchangeTimeout):
        return None, D0
    matched = [t for t in trades if order_id and t.order_id == str(order_id)]
    if not matched or (executed_qty is not None and sum((t.qty for t in matched), D0) != executed_qty):
        return None, D0
    return sum((t.realized_pnl for t in matched), D0), sum((t.commission for t in matched), D0)


async def execute_live_entry(
    session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    *,
    user_id: uuid.UUID,
    intent: TradeIntent,
    decision: RiskDecision,
    mode: str,
) -> Order | None:
    """Send an approved intent to the real exchange and register protection."""
    if mode not in LIVE_MODES:
        raise ValueError(f"unsupported live mode: {mode}")
    if (
        intent.user_id != user_id or decision.user_id != user_id or not decision.approved
        or decision.intent_id != intent.id or decision.mode != mode or intent.mode != mode
    ):
        raise PermissionError("live entry requires a matching approved account risk decision")
    if mode == "MAINNET":
        if not settings.mainnet_enabled:
            raise PermissionError("mainnet is disabled")
        if settings.release_frozen:
            raise PermissionError("RELEASE_FROZEN")
    async with session_factory() as db:
        controls = await db.get(TradingControlState, 1)
        if controls is not None and (controls.emergency_stop or controls.stop_new_trades or controls.pause_ai):
            raise PermissionError("system controls block new exposure")
        config = await db.get(AutopilotConfig, user_id)
        if config is None or not config.enabled or not config.auto_execute or config.execution_mode != mode:
            raise PermissionError("account automatic execution is disabled for this mode")
        if intent.strategy_id is not None:
            strategy = await db.get(Strategy, intent.strategy_id)
            if strategy is None or strategy.user_id != user_id or strategy.state != "ACTIVE":
                raise PermissionError("strategy must belong to this account and be active")
    if config.live_authorized_at is None:
        raise PermissionError("live autopilot requires explicit account authorization")
    async with session_factory() as db:
        client = await resolve_live_client(db, settings, user_id, mode, allow_operator_fallback=False)
    if client is None:
        return None

    try:
        rules = await _rules(client, intent.symbol)
        mark = await client.mark_price(intent.symbol)
        if intent.entry_price is None:
            intent.entry_price = mark.mark_price
        try:
            await client.set_leverage(intent.symbol, max(1, int(intent.requested_leverage or 1)))
        except BinanceAPIError as exc:
            # -4046 = leverage already set; not an error for us.
            if exc.code != -4046:
                logger.warning("set_leverage failed for %s: %s", intent.symbol, exc)

        # Exchange reads may outlast the approval. Recheck the shared interlocks before submission.
        from aion.exchange.venue import can_open_new_risk_shared

        async with session_factory() as db:
            blocked = await agent_mutation_block(db, settings, user_id=user_id, mode=mode, symbol=intent.symbol)
            if blocked:
                raise PermissionError(blocked)
            venue_allowed, venue_reason = await can_open_new_risk_shared(db)
            if not venue_allowed:
                raise PermissionError(venue_reason or "VENUE_ISOLATED")
            if intent.expires_at <= utcnow():
                raise PermissionError("entry intent expired before order submission")

        engine = ExecutionEngine(client, session_factory)
        order = await engine.submit(intent, decision, rules)

        # A market order may come back ACKNOWLEDGED; confirm once.
        if order.status not in TERMINAL_STATES and (
            order.avg_fill_price is None or D(order.filled_quantity) <= 0
        ):
            try:
                ack = await client.query_order(
                    symbol=order.symbol, client_order_id=order.client_order_id
                )
                async with session_factory() as db:
                    fresh = await db.get(Order, order.id, with_for_update=True)
                    if fresh is not None:
                        # Map through the state machine instead of trusting the
                        # raw exchange status string (fix #6: EXPIRED etc. must
                        # land in a state the order state machine knows).
                        mapped = from_exchange_status(ack.status)
                        if mapped is not OrderState.UNKNOWN and can_transition(fresh.status, mapped):
                            fresh.status = mapped.value
                        fresh.exchange_order_id = ack.order_id or fresh.exchange_order_id
                        fresh.filled_quantity = max(D(fresh.filled_quantity or 0), D(ack.executed_qty or 0))
                        fresh.avg_fill_price = ack.avg_price or fresh.avg_fill_price
                        fresh.last_exchange_response = ack.raw
                        db.add(
                            OrderEvent(
                                order_id=fresh.id,
                                event_type="EXCHANGE_CONFIRM",
                                from_status=order.status,
                                to_status=fresh.status,
                                payload={"raw": ack.raw},
                            )
                        )
                        await db.commit()
                        order = fresh
            except (BinanceAPIError, ExchangeNetworkError, ExchangeTimeout):
                pass

        # A PARTIALLY_FILLED market order has REAL exposure on the exchange
        # already: book whatever filled instead of requiring FILLED
        # (audit BUG-04).
        if D(order.filled_quantity) <= 0:
            return order

        async with session_factory() as db:
            existing_id = await db.scalar(
                select(LivePosition.id).where(
                    LivePosition.intent_id == intent.id,
                    LivePosition.status == "OPEN",
                )
            )
            if existing_id is not None:
                # Follow-up fills of the same entry (e.g. the order finished
                # filling after our first sync): top up the managed size and
                # refresh protection instead of ignoring the fill (BUG-04).
                existing = await db.get(LivePosition, existing_id)
                if existing is not None and D(order.filled_quantity) > D(existing.quantity):
                    delta = D(order.filled_quantity) - D(existing.quantity)
                    existing.quantity = D(order.filled_quantity)
                    existing.entry_price = D(order.avg_fill_price or intent.entry_price or 0)
                    existing.margin_usd = (
                        D(existing.quantity) * existing.entry_price / existing.leverage
                    )
                    # Append the ledger row for the increment too, or fee
                    # stats and the learning loop silently miss it
                    # (follow-up audit #6).
                    _delta_fee = (
                        await _recent_trades(client, intent.symbol, order.exchange_order_id)
                    )[1]
                    db.add(
                        Fill(
                            order_id=order.id,
                            exchange_trade_id=f"live-{order.exchange_order_id or order.id}-topup"[:64],
                            symbol=intent.symbol,
                            side=intent.side,
                            price=existing.entry_price,
                            quantity=delta,
                            quote_quantity=delta * existing.entry_price,
                            commission=_delta_fee,
                            commission_asset="USDT",
                            realized_pnl=None,
                            is_maker=False,
                            traded_at=utcnow(),
                        )
                    )
                    await db.commit()
                    await ensure_protection(client, session_factory, existing.id)
                return order

            qty = D(order.filled_quantity)
            entry_price = D(order.avg_fill_price or intent.entry_price or 0)
            leverage = max(1, int(intent.requested_leverage or 1))
            position = LivePosition(
                user_id=user_id,
                mode=mode,
                intent_id=intent.id,
                entry_order_id=order.id,
                symbol=intent.symbol,
                position_side=intent.position_side,
                quantity=qty,
                entry_price=entry_price,
                stop_loss=intent.stop_loss,
                take_profit=intent.take_profit,
                leverage=leverage,
                margin_usd=qty * entry_price / leverage,
                status="OPEN",
                opened_at=utcnow(),
            )
            db.add(position)
            await db.flush()

            _entry_realized, entry_fee = await _recent_trades(
                client, intent.symbol, order.exchange_order_id
            )
            db.add(
                Fill(
                    order_id=order.id,
                    exchange_trade_id=f"live-{order.exchange_order_id or order.id}"[:64],
                    symbol=intent.symbol,
                    side=intent.side,
                    price=entry_price,
                    quantity=qty,
                    quote_quantity=qty * entry_price,
                    commission=entry_fee,
                    commission_asset="USDT",
                    realized_pnl=None,
                    is_maker=False,
                    traded_at=utcnow(),
                )
            )
            await db.commit()
            await ensure_protection(client, session_factory, position.id)

            await notify(
                session_factory,
                user_id=user_id,
                title=f"AI 已开仓 {intent.symbol} {intent.position_side}",
                body=(
                    f"成交 {qty} @ {entry_price}，{leverage}x；"
                    f"止损 {intent.stop_loss or '—'}，止盈 {intent.take_profit or '—'}"
                ),
                kind="trade",
                level="INFO",
                data={"position_id": str(position.id), "mode": mode},
            )
            await publish_event(
                "order",
                {
                    "event": "entry_filled",
                    "symbol": intent.symbol,
                    "mode": mode,
                    "position_id": str(position.id),
                    "quantity": str(qty),
                    "price": str(entry_price),
                },
                symbol=intent.symbol,
            )
        return order
    finally:
        await client.aclose()


async def _resolve_exit_reason(
    client: BinanceFuturesClient, position: LivePosition, *, superseded: list[tuple[str, str]],
) -> tuple[str, OrderAck | None]:
    """Find which protective order has confirmed execution evidence."""
    for order_id, reason in (
        (position.sl_order_id, "SL"),
        (position.tp_order_id, "TP"),
        *superseded,
    ):
        if not order_id:
            continue
        try:
            ack = await client.query_order(symbol=position.symbol, order_id=order_id)
        except (BinanceAPIError, ExchangeNetworkError, ExchangeTimeout):
            continue
        if (
            ack.status == "FILLED" and ack.avg_price > D0 and ack.order_id == order_id
            and ack.symbol == position.symbol and ack.side == _exit_side(position.position_side)
            and ack.position_side in (position.position_side, "BOTH")
        ):
            return reason, ack
    return "SYNC", None


@dataclass(frozen=True, slots=True)
class AgentExitRequest:
    run_id: uuid.UUID
    percentage: int

    @property
    def client_order_id(self) -> str:
        return f"aex-{self.run_id.hex}"


async def close_live_position(
    session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    position_id: uuid.UUID,
    *,
    reason: str = "MANUAL",
    allow_operator_fallback: bool = True,
    recover_only: bool = False,
    agent_request: AgentExitRequest | None = None,
) -> bool:
    """Serialize manual and patrol exits for this managed position."""
    async with distributed_lock(f"live-exit:{position_id}", wait_seconds=0) as acquired:
        if not acquired:
            return False
        return await _close_live_position(
            session_factory, settings, position_id, reason=reason,
            allow_operator_fallback=allow_operator_fallback and agent_request is None,
            recover_only=recover_only, agent_request=agent_request,
        )


def _matching_live_position(
    positions: list[Any], symbol: str, position_side: str,
) -> Any | None:
    return next((
        row for row in positions
        if row.symbol == symbol and row.quantity != D0
        and (
            row.position_side == position_side
            or (row.position_side == "BOTH" and (row.quantity > D0) == (position_side == "LONG"))
        )
    ), None)


async def _claim_live_exit(
    session_factory: async_sessionmaker[AsyncSession], settings: Settings, position_id: uuid.UUID,
    live_quantity: Decimal, reason: str, *,
    agent_request: AgentExitRequest | None = None,
    rules: SymbolRules | None = None,
) -> Order | None:
    async with session_factory() as db:
        position = await db.get(LivePosition, position_id, with_for_update=True)
        if position is None or position.status != "OPEN" or position.exit_order_id is not None:
            return None
        run = None
        if agent_request is not None:
            run = await db.get(AgentRun, agent_request.run_id, with_for_update=True)
            if (
                run is None or run.user_id != position.user_id or run.mode != position.mode
                or run.symbol != position.symbol or run.trigger != "autopilot"
            ):
                raise AppError(ErrorCode.NOT_FOUND, "Position not found.")
            if await db.scalar(select(Order.id).where(Order.client_order_id == agent_request.client_order_id)):
                raise AppError(ErrorCode.CONFLICT, "Exit request already exists.",
                               details={"reason_code": "EXIT_REQUEST_CONFLICT"})
        percentage = agent_request.percentage if agent_request is not None else 100
        quantity = min(live_quantity, D(position.quantity) * percentage / 100)
        if rules is not None:
            try:
                quantity = rules.quantize_qty_for(quantity, "MARKET")
                rules.check_qty_for(quantity, "MARKET")
            except SymbolRuleError as exc:
                raise AppError(ErrorCode.VALIDATION_ERROR, "Invalid exit quantity.",
                               details={"reason_code": "EXIT_QUANTITY_BELOW_MINIMUM"}) from exc
        intent_id = position.intent_id
        risk_decision_id = None
        if run is not None:
            intent_key = f"agent-exit-{run.id}"
            previous = await db.scalar(select(TradeIntent).where(TradeIntent.intent_key == intent_key))
            if previous is not None:
                raise AppError(
                    ErrorCode.RISK_REJECTED, "Exit intent already evaluated.",
                    details={"reason_codes": previous.rejection_detail.get("reason_codes", ["EXIT_REQUEST_CONFLICT"])},
                )
            intent = TradeIntent(
                intent_key=intent_key, run_id=run.id, user_id=position.user_id, mode=position.mode,
                symbol=position.symbol, side=_exit_side(position.position_side), position_side=position.position_side,
                intent_type="EXIT" if percentage == 100 else "REDUCE", order_type="MARKET",
                quantity=quantity, entry_price=position.entry_price, expires_at=utcnow() + dt.timedelta(minutes=5),
            )
            db.add(intent)
            await db.flush()
            decision = await evaluate_exit_intent(db, settings, intent)
            run.intent_id = intent.id
            intent.status = "APPROVED" if decision.approved else "REJECTED"
            if not decision.approved:
                intent.rejection_code = decision.reason_codes[0]
                intent.rejection_detail = {"reason_codes": decision.reason_codes}
                await db.commit()
                raise AppError(
                    ErrorCode.RISK_REJECTED, "Exit risk decision refused.",
                    details={"reason_codes": decision.reason_codes},
                )
            intent_id, risk_decision_id = intent.id, decision.id
        order = Order(
            client_order_id=agent_request.client_order_id if agent_request else f"aion-exit-{uuid.uuid4().hex[:25]}",
            user_id=position.user_id, mode=position.mode, intent_id=intent_id, risk_decision_id=risk_decision_id,
            symbol=position.symbol, side=_exit_side(position.position_side),
            position_side=position.position_side, order_type="MARKET", purpose="EXIT", reduce_only=True,
            quantity=quantity, status=OrderState.SUBMITTED.value,
            time_in_force="GTC", submit_attempts=1, submitted_at=utcnow(),
        )
        db.add(order)
        await db.flush()
        position.exit_order_id = order.id
        evidence = {"position_id": str(position.id), "reason": reason, "percentage": percentage}
        if agent_request:
            evidence["run_id"] = str(agent_request.run_id)
        db.add(OrderEvent(
            order_id=order.id, event_type="EXIT_REQUEST", to_status=order.status,
            payload=evidence,
        ))
        await db.commit()
        return order


async def _query_live_exit(client: BinanceFuturesClient, order: Order) -> OrderAck | None:
    try:
        return await client.query_order(
            symbol=order.symbol, order_id=order.exchange_order_id,
            client_order_id=None if order.exchange_order_id else order.client_order_id,
        )
    except (BinanceAPIError, ExchangeNetworkError, ExchangeTimeout):
        return None


def _matches_exit_order(order: Order, ack: OrderAck) -> bool:
    return (
        ack.symbol == order.symbol and ack.side == order.side and ack.order_type == order.order_type
        and (not ack.client_order_id or ack.client_order_id == order.client_order_id)
        and (not order.exchange_order_id or not ack.order_id or ack.order_id == order.exchange_order_id)
        and (not ack.position_side or ack.position_side in {order.position_side, "BOTH"})
        and (ack.orig_qty == D0 or ack.orig_qty == order.quantity)
    )


async def _cancel_exit_protection(
    client: BinanceFuturesClient, db: AsyncSession, position: LivePosition, exit_exchange_id: str | None,
) -> None:
    handoffs = await pending_protection_handoffs(db, position)
    ids = dict.fromkeys((
        position.sl_order_id, position.tp_order_id, *(event.payload["old_order_id"] for _, event in handoffs),
    ))
    for protective_id in ids:
        if protective_id and protective_id != exit_exchange_id:
            with contextlib.suppress(BinanceAPIError, ExchangeNetworkError, ExchangeTimeout):
                ack = await client.cancel_order(symbol=position.symbol, order_id=protective_id)
                if protective_id.startswith("algo:") and ack.status == "CANCELED" and ack.order_id == protective_id:
                    await db.execute(update(Order).where(
                        Order.user_id == position.user_id, Order.mode == position.mode, Order.symbol == position.symbol,
                        Order.exchange_order_id == protective_id, Order.purpose == "PROTECTIVE",
                        Order.status.not_in(TERMINAL_STATES),
                    ).values(status=OrderState.CANCELED.value, terminal_at=utcnow()))
    for label in ("sl", "tp"):
        pending = await _pending_protection(db, position, label)
        if pending is not None:
            order, claim = pending
            transport = claim.payload.get("transport")
            cancel = client.cancel_algo_order if transport == "algo" else client.cancel_order
            with contextlib.suppress(BinanceAPIError, ExchangeNetworkError, ExchangeTimeout):
                ack = await cancel(symbol=position.symbol, client_order_id=order.client_order_id)
                if transport == "algo":
                    ack = await _query_protection(
                        client, position.symbol, client_order_id=order.client_order_id, transport=transport,
                    )
                await _confirm_protection(db, position, order, ack)


async def _record_triggered_protection(
    db: AsyncSession, position: LivePosition, ack: OrderAck, pnl: Decimal, fee: Decimal,
) -> None:
    order = await db.scalar(select(Order).where(
        Order.user_id == position.user_id, Order.mode == position.mode, Order.symbol == position.symbol,
        Order.exchange_order_id == ack.order_id, Order.purpose == "PROTECTIVE",
    ).with_for_update())
    if order is None:
        return
    previous = order.status
    if can_transition(previous, OrderState.FILLED):
        order.status = OrderState.FILLED.value
    order.terminal_at = order.terminal_at or utcnow()
    order.filled_quantity = max(order.filled_quantity, ack.executed_qty)
    order.avg_fill_price = ack.avg_price
    position.exit_order_id = order.id
    db.add(OrderEvent(
        order_id=order.id, event_type="PROTECTION_TRIGGERED", from_status=previous, to_status=order.status,
        payload={"actual_order_id": ack.actual_order_id},
    ))
    db.add(Fill(
        order_id=order.id, exchange_trade_id=f"{order.id.hex}:algo:{ack.actual_order_id}",
        symbol=order.symbol, side=order.side, price=ack.avg_price, quantity=position.quantity,
        quote_quantity=ack.avg_price * position.quantity, commission=fee, commission_asset="USDT",
        realized_pnl=pnl, is_maker=False,
        traded_at=dt.datetime.fromtimestamp(ack.update_time_ms / 1000, dt.UTC) if ack.update_time_ms else utcnow(),
    ))


async def _record_live_close(
    db: AsyncSession, position: LivePosition, *, reason: str, exit_price: Decimal,
    realized: Decimal | None, exit_fee: Decimal,
) -> Decimal:
    position.status = "CLOSED"
    position.exit_reason = reason[:16]
    position.closed_at = utcnow()
    position.protection_status = "CLOSED"

    intent = await db.get(TradeIntent, position.intent_id) if position.intent_id else None
    entry_fee = D0
    if position.entry_order_id:
        entry_fee = D(await db.scalar(select(func.coalesce(func.sum(Fill.commission), D0)).where(
            Fill.order_id == position.entry_order_id,
        )))
    quantity = D(position.quantity)
    gross = (exit_price - D(position.entry_price)) * quantity
    if position.position_side == "SHORT":
        gross = -gross
    pnl = (realized if realized is not None else gross) - exit_fee - entry_fee
    risk = abs(D(position.entry_price) - D(position.stop_loss)) * quantity if position.stop_loss else D0
    regime = None
    if intent is not None and intent.run_id is not None:
        msg = await db.scalar(select(AgentMessage).where(
            AgentMessage.run_id == intent.run_id, AgentMessage.agent_name == "market_regime",
            AgentMessage.status == "OK",
        ).limit(1))
        if msg is not None:
            regime = str((msg.structured or {}).get("regime") or "")[:32] or None
    db.add(TradeOutcome(
        strategy_version_id=intent.strategy_version_id if intent else None,
        mode=position.mode,
        user_id=position.user_id, intent_id=position.intent_id, run_id=intent.run_id if intent else None,
        strategy_id=intent.strategy_id if intent else None, symbol=position.symbol,
        position_side=position.position_side, quantity=quantity, entry_price=D(position.entry_price),
        exit_price=exit_price, pnl_usd=pnl, fee_usd=entry_fee + exit_fee,
        r_multiple=pnl / risk if risk > D0 else None,
        holding_minutes=D(str((position.closed_at - position.opened_at).total_seconds() / 60)),
        regime=regime, confidence=intent.confidence if intent else None,
        exit_reason=reason[:16], opened_at=position.opened_at, closed_at=position.closed_at,
    ))
    return pnl


async def _apply_live_exit(
    session_factory: async_sessionmaker[AsyncSession], client: BinanceFuturesClient,
    position_id: uuid.UUID, order_id: uuid.UUID, ack: OrderAck | None, reason: str,
    *, rejected_code: str | int | None = None,
) -> Decimal | None:
    async with session_factory() as db:
        position = await db.get(LivePosition, position_id, with_for_update=True)
        order = await db.get(Order, order_id, with_for_update=True)
        if position is None or order is None or position.status != "OPEN" or position.exit_order_id != order.id:
            return None
        previous = OrderState(order.status)
        if rejected_code is not None:
            target = OrderState.REJECTED
            order.error_code = str(rejected_code)
            executed = D0
        elif ack is not None and _matches_exit_order(order, ack):
            target = from_exchange_status(ack.status)
            executed = D(ack.executed_qty)
            if executed < D(order.filled_quantity) or executed > D(order.quantity):
                return None
            order.exchange_order_id = ack.order_id or order.exchange_order_id
            if ack.avg_price > D0:
                order.avg_fill_price = ack.avg_price
                order.price = ack.avg_price
        else:
            target = OrderState.UNKNOWN
            executed = D(order.filled_quantity)

        if target is not previous and not can_transition(previous, target):
            return None
        order.status = target.value
        order.filled_quantity = executed
        order.last_exchange_response = {"source": "exit_reconcile", "status": order.status}
        if target in TERMINAL_STATES:
            order.terminal_at = order.terminal_at or utcnow()
        if target is not previous:
            db.add(OrderEvent(
                order_id=order.id, event_type="EXIT_STATUS", from_status=previous.value,
                to_status=order.status, payload={"reason": reason},
            ))
        if target is OrderState.UNKNOWN:
            await db.commit()
            return None

        booked_qty, booked_quote, booked_fee, booked_pnl = (await db.execute(select(
            func.coalesce(func.sum(Fill.quantity), D0), func.coalesce(func.sum(Fill.quote_quantity), D0),
            func.coalesce(func.sum(Fill.commission), D0), func.coalesce(func.sum(Fill.realized_pnl), D0),
        ).where(Fill.order_id == order.id))).one()
        delta = executed - booked_qty
        if delta < D0 or delta > D(position.quantity):
            return None
        if delta == D0:
            if target in TERMINAL_STATES:
                position.exit_order_id = None
                if executed == D0 and order.risk_decision_id is not None:
                    code = order.error_code or f"EXIT_{order.status}"
                    await db.execute(update(TradeIntent).where(TradeIntent.id == order.intent_id).values(
                        status="REJECTED", rejection_code=code, rejection_detail={"reason_codes": [code]},
                    ))
            await db.commit()
            return None

        if ack is None or ack.avg_price <= D0:
            await db.commit()
            return None
        delta_quote = ack.avg_price * executed - booked_quote
        if delta_quote <= D0:
            await db.commit()
            return None
        exit_price = delta_quote / delta
        realized, total_fee = await _recent_trades(
            client, position.symbol, order.exchange_order_id, executed_qty=executed,
        )
        fee = max(D0, total_fee - booked_fee)
        leg_realized = realized - (booked_pnl + booked_fee) if realized is not None else None
        closes = delta == D(position.quantity)
        if closes:
            await _cancel_exit_protection(client, db, position, order.exchange_order_id)
            pnl = await _record_live_close(
                db, position, reason=reason, exit_price=exit_price, realized=leg_realized, exit_fee=fee,
            )
        else:
            gross = (exit_price - D(position.entry_price)) * delta
            if position.position_side == "SHORT":
                gross = -gross
            pnl = (leg_realized if leg_realized is not None else gross) - fee
            position.quantity = D(position.quantity) - delta
            position.margin_usd = position.quantity * D(position.entry_price) / position.leverage
            position.protection_status = "UNKNOWN"
            if target in TERMINAL_STATES:
                position.exit_order_id = None
        db.add(Fill(
            order_id=order.id, exchange_trade_id=f"exit:{uuid.uuid5(order.id, format(executed, '.12f')).hex}",
            symbol=order.symbol, side=order.side, price=exit_price, quantity=delta,
            quote_quantity=delta_quote, commission=fee, commission_asset="USDT",
            realized_pnl=pnl, is_maker=False, traded_at=utcnow(),
        ))
        payload = {"position_id": str(position.id), "quantity": str(delta)}
        if not closes:
            payload["partial_realized_pnl"] = str(pnl)
        db.add(OrderEvent(
            order_id=order.id, event_type="EXIT_FILL_ACCOUNTED", to_status=order.status, payload=payload,
        ))
        if order.risk_decision_id is not None:
            await db.execute(
                update(TradeIntent).where(TradeIntent.id == order.intent_id).values(status="EXECUTED")
            )
        await db.commit()
        if not closes:
            with contextlib.suppress(ExchangeError):
                await ensure_protection(client, session_factory, position.id, already_locked=True)
        return pnl if closes else None


async def _close_live_position(
    session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    position_id: uuid.UUID,
    *,
    reason: str,
    allow_operator_fallback: bool,
    recover_only: bool = False,
    agent_request: AgentExitRequest | None = None,
) -> bool:
    async with session_factory() as db:
        position = await db.get(LivePosition, position_id)
        if position is None or position.status != "OPEN":
            return False
        pending = await db.get(Order, position.exit_order_id) if position.exit_order_id else None
        if agent_request is not None:
            order = await db.scalar(select(Order).where(Order.client_order_id == agent_request.client_order_id))
            if order is not None:
                request = await db.scalar(select(OrderEvent).where(
                    OrderEvent.order_id == order.id, OrderEvent.event_type == "EXIT_REQUEST",
                ))
                if (
                    request is None or request.payload.get("position_id") != str(position.id)
                    or request.payload.get("percentage") != agent_request.percentage
                ):
                    raise AppError(ErrorCode.CONFLICT, "Exit request does not match.",
                                   details={"reason_code": "EXIT_REQUEST_CONFLICT"})
                if pending is None or pending.id != order.id:
                    return False
            elif position.exit_order_id is not None:
                raise AppError(ErrorCode.CONFLICT, "Another exit is pending.",
                               details={"reason_code": "EXIT_IN_PROGRESS"})
            blocked = await agent_mutation_block(
                db, settings, user_id=position.user_id, mode=position.mode, symbol=position.symbol,
            )
            if blocked:
                raise AppError(ErrorCode.SAFETY_LOCK, "Agent exit blocked.", details={"reason_code": blocked})
        if pending is None and (recover_only or position.exit_order_id is not None):
            return False
        if pending is not None:
            claim = await db.scalar(select(OrderEvent).where(
                OrderEvent.order_id == pending.id, OrderEvent.event_type == "EXIT_REQUEST",
            ))
            if (
                claim is None or claim.payload.get("position_id") != str(position.id)
                or pending.user_id != position.user_id or pending.mode != position.mode
                or pending.symbol != position.symbol or pending.position_side != position.position_side
                or pending.purpose != "EXIT" or not pending.reduce_only
                or pending.side != _exit_side(position.position_side)
            ):
                return False
            reason = claim.payload["reason"]
            if claim.payload.get("run_id") is not None:
                allow_operator_fallback = False
        client = await resolve_live_client(
            db, settings, position.user_id, position.mode, allow_operator_fallback=allow_operator_fallback,
        )
    if client is None:
        return False

    try:
        if pending is not None:
            ack = await _query_live_exit(client, pending)
            pnl = await _apply_live_exit(session_factory, client, position.id, pending.id, ack, reason)
        else:
            live = _matching_live_position(
                await client.positions(symbol=position.symbol), position.symbol, position.position_side,
            )
            if live is None:
                await ensure_protection(client, session_factory, position.id, already_locked=True, recover_only=True)
                async with session_factory() as db:
                    position = await db.get(LivePosition, position.id)
                    if position is None or position.status != "OPEN":
                        return False
                    superseded = [
                        (event.payload["old_order_id"], event.payload["label"].upper())
                        for _, event in await pending_protection_handoffs(db, position)
                    ]
                reason, triggered = await _resolve_exit_reason(client, position, superseded=superseded)
                if triggered is None or triggered.order_id is None:
                    return False
                exit_price = D(triggered.avg_price)
                realized = None
                fee = D0
                if triggered.actual_order_id is None or triggered.executed_qty == D(position.quantity):
                    realized, fee = await _recent_trades(
                        client, position.symbol, triggered.actual_order_id or triggered.order_id,
                        executed_qty=triggered.executed_qty if triggered.actual_order_id else None,
                    )
                async with session_factory() as db:
                    fresh = await db.get(LivePosition, position.id, with_for_update=True)
                    if fresh is None or fresh.status != "OPEN" or fresh.exit_order_id is not None:
                        return False
                    if triggered.actual_order_id and triggered.executed_qty < D(fresh.quantity):
                        return False
                    await _cancel_exit_protection(client, db, fresh, triggered.order_id)
                    pnl = await _record_live_close(
                        db, fresh, reason=reason, exit_price=exit_price, realized=realized, exit_fee=fee,
                    )
                    if triggered.actual_order_id:
                        await _record_triggered_protection(db, fresh, triggered, pnl, fee)
                    await db.commit()
            else:
                rules = await _rules(client, position.symbol) if agent_request and agent_request.percentage < 100 else None
                order = await _claim_live_exit(
                    session_factory, settings, position.id, live.abs_quantity, reason,
                    agent_request=agent_request, rules=rules,
                )
                if order is None:
                    return False
                if agent_request is not None:
                    async with session_factory() as db:
                        blocked = await agent_mutation_block(
                            db, settings, user_id=position.user_id, mode=position.mode, symbol=position.symbol,
                        )
                    if blocked:
                        await _apply_live_exit(
                            session_factory, client, position.id, order.id, None, reason, rejected_code=blocked,
                        )
                        return False
                ack = None
                rejected_code = None
                try:
                    # Hedge accounts close the named leg with the opposite side.
                    # Binance accepts reduceOnly only for one-way orders.
                    ack = await client.new_order(
                        symbol=order.symbol, side=order.side, position_side=live.position_side,
                        order_type=order.order_type, quantity=order.quantity,
                        client_order_id=order.client_order_id, reduce_only=live.position_side == "BOTH",
                    )
                except BinanceAPIError as exc:
                    if not exc.retryable:
                        rejected_code = exc.code
                except (ExchangeNetworkError, ExchangeTimeout):
                    pass
                if rejected_code is None and (ack is None or ack.status != "FILLED"):
                    if ack is not None and _matches_exit_order(order, ack):
                        order.exchange_order_id = ack.order_id
                    confirmed = await _query_live_exit(client, order)
                    if confirmed is not None and _matches_exit_order(order, confirmed) and (
                        ack is None or not _matches_exit_order(order, ack) or confirmed.executed_qty >= ack.executed_qty
                    ):
                        ack = confirmed
                pnl = await _apply_live_exit(
                    session_factory, client, position.id, order.id, ack, reason, rejected_code=rejected_code,
                )

        if pnl is None:
            return False
        await notify(
            session_factory,
            user_id=position.user_id,
            title=f"AI 已平仓 {position.symbol}（{reason}）",
            body=f"盈亏 {pnl:.2f} USDT",
            kind="trade",
            level="INFO" if pnl >= 0 else "WARNING",
            data={"position_id": str(position.id), "pnl": str(pnl), "mode": position.mode},
        )
        await publish_event(
            "order",
            {"event": "position_closed", "symbol": position.symbol, "mode": position.mode,
             "reason": reason, "pnl": str(pnl)},
            symbol=position.symbol,
        )
        return True
    finally:
        await client.aclose()


async def _sync_user_mode(
    session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    user_id: uuid.UUID,
    mode: str,
) -> None:
    async with session_factory() as db:
        client = await resolve_live_client(db, settings, user_id, mode, allow_operator_fallback=False)
        owned_client = client is not None
        if client is None:
            client = await resolve_live_client(db, settings, user_id, mode)
        cfg = await db.get(AutopilotConfig, user_id)
    if client is None:
        return
    hold_limit_minutes = int(cfg.max_holding_minutes) if cfg and cfg.intraday else None
    try:
        await ExecutionEngine(client, session_factory).recover_pending(
            user_id=user_id, mode=mode, owned_client=owned_client,
        )
        info = await client.account_info()
        snapshot_started = utcnow()
        open_positions = [p for p in await client.positions() if p.is_open]
        positions_to_protect = []

        async with session_factory() as db:
            previous_peak = await db.scalar(
                select(AccountSnapshot.equity_peak_usd)
                .where(AccountSnapshot.user_id == user_id, AccountSnapshot.mode == mode)
                .order_by(AccountSnapshot.captured_at.desc())
                .limit(1)
            )
            peak = max(D(previous_peak) if previous_peak is not None else D0, info.total_margin_balance)
            drawdown = (
                (peak - info.total_margin_balance) / peak * 100 if peak > 0 else D0
            )
            # A successful account sync IS a health check: refresh
            # last_checked_at so the risk engine's 5-minute freshness window
            # tracks real syncs instead of only key-verification time
            # (follow-up audit #2).
            accounts = (
                await db.execute(
                    select(ExchangeAccount).where(
                        ExchangeAccount.user_id == user_id,
                        ExchangeAccount.mode == mode,
                        ExchangeAccount.is_active.is_(True),
                    )
                )
            ).scalars().all()
            for account_row in accounts:
                account_row.last_checked_at = utcnow()
            # One shared batch timestamp: risk service picks the snapshots of
            # one sync round by exact captured_at, so per-row utcnow() could
            # leave earlier rows invisible to the risk context.
            batch_ts = utcnow()
            db.add(
                AccountSnapshot(
                    user_id=user_id,
                    mode=mode,
                    captured_at=batch_ts,
                    total_wallet_balance=info.total_wallet_balance,
                    total_unrealized_pnl=info.total_unrealized_pnl,
                    total_margin_balance=info.total_margin_balance,
                    available_balance=info.available_balance,
                    total_initial_margin=info.total_initial_margin,
                    total_maint_margin=info.total_maint_margin,
                    margin_ratio=(
                        # Fraction (0.15 = 15%), matching risk.engine semantics.
                        info.total_maint_margin / info.total_margin_balance
                        if info.total_margin_balance > 0
                        else None
                    ),
                    equity_peak_usd=peak,
                    drawdown_pct=drawdown,
                    # Real day-PnL from recorded fills, so DAILY_LOSS_LIMIT works live
                    # instead of always reading zero.
                    daily_realized_pnl=await _daily_realized_pnl(db, user_id, mode),
                    raw={"source": "exchange", "can_trade": info.can_trade},
                )
            )

            orders_by_symbol: dict[str, list[OrderAck]] = {}
            for pos in open_positions:
                if pos.symbol not in orders_by_symbol:
                    orders_by_symbol[pos.symbol] = []
                    with contextlib.suppress(BinanceAPIError, ExchangeNetworkError, ExchangeTimeout):
                        orders_by_symbol[pos.symbol] = await client.open_orders(symbol=pos.symbol)
                        orders_by_symbol[pos.symbol] += await client.open_algo_orders(symbol=pos.symbol)
                side = pos.position_side
                if side == "BOTH":
                    side = "LONG" if pos.quantity > 0 else "SHORT"
                has_sl, has_tp = (
                    any(_matches_protection(
                        order, symbol=pos.symbol, position_side=side,
                        quantity=pos.abs_quantity, order_types=types,
                    ) for order in orders_by_symbol[pos.symbol])
                    for types in (STOP_TYPES, TAKE_PROFIT_TYPES)
                )
                db.add(
                    PositionSnapshot(
                        user_id=user_id,
                        mode=mode,
                        captured_at=batch_ts,
                        symbol=pos.symbol,
                        position_side=pos.position_side,
                        quantity=pos.abs_quantity,
                        entry_price=pos.entry_price,
                        mark_price=pos.mark_price,
                        unrealized_pnl=pos.unrealized_pnl,
                        liquidation_price=pos.liquidation_price or None,
                        isolated_margin=pos.isolated_margin,
                        leverage=pos.leverage,
                        margin_mode=pos.margin_mode,
                        has_stop_loss=has_sl,
                        has_take_profit=has_tp,
                        protection_verified_at=batch_ts if has_sl else None,
                    )
                )

            live_rows = (
                await db.execute(
                    select(LivePosition).where(
                        LivePosition.user_id == user_id,
                        LivePosition.mode == mode,
                        LivePosition.status == "OPEN",
                    ).order_by(LivePosition.id).with_for_update()
                )
            ).scalars().all()
            recently_closed = set(await db.scalars(
                select(OrderEvent.payload["position_id"].as_string()).join(Order).where(
                    Order.user_id == user_id, Order.mode == mode,
                    OrderEvent.event_type == "EXIT_FILL_ACCOUNTED", OrderEvent.created_at >= snapshot_started,
                )
            ))

            for position in live_rows:
                if position.exit_order_id is not None or str(position.id) in recently_closed:
                    continue
                exchange_pos = _matching_live_position(open_positions, position.symbol, position.position_side)
                if exchange_pos is None:
                    continue
                if exchange_pos.position_side not in (position.position_side, "BOTH"):
                    continue
                # Signed positionAmt must never leak into risk math: shorts
                # are negative on the exchange and would offset long notional.
                position.quantity = exchange_pos.abs_quantity
                position.entry_price = exchange_pos.entry_price
                position.leverage = exchange_pos.leverage or position.leverage
                positions_to_protect.append(position.id)
            await db.commit()

        for position_id in positions_to_protect:
            await ensure_protection(client, session_factory, position_id)

        # Close positions whose protection triggered or that timed out.
        async with session_factory() as db:
            live_rows = (
                await db.execute(
                    select(LivePosition).where(
                        LivePosition.user_id == user_id,
                        LivePosition.mode == mode,
                        LivePosition.status == "OPEN",
                    )
                )
            ).scalars().all()
            live_ids = [(p.id, p.symbol, p.position_side, p.exit_order_id is not None) for p in live_rows]

        for position_id, symbol, position_side, pending_exit in live_ids:
            if pending_exit:
                await close_live_position(session_factory, settings, position_id, recover_only=True)
                continue
            try:
                exchange_positions = await client.positions(symbol=symbol)
            except (BinanceAPIError, ExchangeNetworkError, ExchangeTimeout):
                continue
            # Hedge mode: match the position side too, never just the symbol —
            # LONG and SHORT on one symbol are independent positions.
            live = _matching_live_position(exchange_positions, symbol, position_side)
            if live is None:
                await close_live_position(
                    session_factory, settings, position_id, reason="SYNC"
                )
                continue

            async with session_factory() as db:
                position = await db.get(LivePosition, position_id)
                if position is None or position.status != "OPEN":
                    continue
                mark = D(live.mark_price)
                exit_reason: str | None = None
                if position.position_side == "LONG":
                    if position.stop_loss is not None and mark <= D(position.stop_loss):
                        exit_reason = "SL"
                    elif position.take_profit is not None and mark >= D(position.take_profit):
                        exit_reason = "TP"
                else:
                    if position.stop_loss is not None and mark >= D(position.stop_loss):
                        exit_reason = "SL"
                    elif position.take_profit is not None and mark <= D(position.take_profit):
                        exit_reason = "TP"
                if exit_reason is None:
                    age_minutes = (utcnow() - position.opened_at).total_seconds() / 60
                    if hold_limit_minutes is not None and age_minutes >= hold_limit_minutes:
                        exit_reason = "TIMEOUT"
            if exit_reason is not None:
                await close_live_position(
                    session_factory, settings, position_id, reason=exit_reason
                )

        # Full reconciliation against the exchange is the source of truth:
        # differences land in ReconciliationRun (blocking) and the risk engine
        # refuses new risk while unresolved (follow-up audit #1 — this module
        # existed but was never wired into the production loop).
        try:
            async with session_factory() as db:
                await reconcile(client, db, mode=mode, user_id=user_id)
        except ExchangeError:
            logger.warning("reconciliation failed user=%s mode=%s", user_id, mode)
    except (BinanceAPIError, ExchangeNetworkError, ExchangeTimeout) as exc:
        logger.warning("live sync failed user=%s mode=%s: %s", user_id, mode, exc)
    finally:
        await client.aclose()


async def reconcile_live_accounts(
    session_factory: async_sessionmaker[AsyncSession], settings: Settings
) -> int:
    """Sync every user that has live credentials or open live positions."""
    if _RECONCILE_LOCK.locked():
        return 0
    async with _RECONCILE_LOCK:
        async with session_factory() as db:
            account_rows = (
                await db.execute(
                    select(ExchangeAccount.user_id, ExchangeAccount.mode).where(
                        ExchangeAccount.is_active.is_(True),
                        ExchangeAccount.mode.in_(LIVE_MODES),
                    )
                )
            ).all()
            position_rows = (
                await db.execute(
                    select(LivePosition.user_id, LivePosition.mode)
                    .where(LivePosition.status == "OPEN")
                    .distinct()
                )
            ).all()
        targets: set[tuple[uuid.UUID, str]] = set()
        for uid, mode in account_rows + position_rows:
            if uid is None or mode not in LIVE_MODES:
                continue
            targets.add((uid if isinstance(uid, uuid.UUID) else uuid.UUID(str(uid)), str(mode)))
        completed = 0
        for uid, mode in targets:
            async with distributed_lock(f"execution-account:{uid}:{mode}", ttl_seconds=120, wait_seconds=0) as acquired:
                if acquired:
                    await _sync_user_mode(session_factory, settings, uid, mode)
                    completed += 1
        return completed


async def run_reconcile_forever(
    session_factory: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    import os

    interval = int(os.environ.get("AION_ACCOUNT_SYNC_SECONDS", "30"))
    logger.info("live account reconcile loop started (interval=%ss)", interval)
    while True:
        try:
            await reconcile_live_accounts(session_factory, settings)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - keep the loop alive
            logger.exception("live account reconcile failed")
        await asyncio.sleep(interval)


async def _apply_order_update(
    db: AsyncSession, user_id: uuid.UUID, mode: str, update: Any
) -> bool:
    """Apply one ORDER_TRADE_UPDATE to the local order book. Returns applied."""
    from sqlalchemy import or_

    order = await db.scalar(
        select(Order).where(
            Order.user_id == user_id,
            Order.mode == mode,
            or_(
                Order.client_order_id == update.client_order_id,
                Order.exchange_order_id == update.order_id,
            ),
        ).with_for_update()
    )
    if order is None:
        return False
    previous = order.status
    mapped = from_exchange_status(update.status)
    if mapped is not OrderState.UNKNOWN and can_transition(previous, mapped):
        order.status = mapped.value
    if update.cum_filled_qty is not None:
        order.filled_quantity = max(D(order.filled_quantity or 0), D(update.cum_filled_qty))
    if update.avg_price and update.avg_price > 0:
        order.avg_fill_price = update.avg_price

    managed_exit = order.purpose == "EXIT" and await db.scalar(
        select(select(OrderEvent.id).where(
            OrderEvent.order_id == order.id, OrderEvent.event_type == "EXIT_REQUEST",
        ).exists())
    )
    # ORDER_TRADE_UPDATE carries the incremental last fill and Binance trade ID.
    # A managed exit books fills together with its position from REST evidence.
    if (
        not managed_exit
        and update.execution_type == "TRADE"
        and update.trade_id
        and update.last_filled_qty > 0
        and update.last_price > 0
    ):
        exchange_trade_id = f"{order.id.hex}:{update.trade_id}"[:64]
        legacy_trade_id = f"{update.symbol}:{update.trade_id}"[:64]
        already_recorded = await db.scalar(
            select(Fill.id).where(
                Fill.order_id == order.id, Fill.exchange_trade_id.in_((exchange_trade_id, legacy_trade_id)),
            )
        )
        if already_recorded is None:
            qty = D(update.last_filled_qty)
            price = D(update.last_price)
            db.add(
                Fill(
                    order_id=order.id,
                    exchange_trade_id=exchange_trade_id,
                    symbol=order.symbol,
                    side=order.side,
                    price=price,
                    quantity=qty,
                    quote_quantity=qty * price,
                    commission=D(update.commission or 0),
                    commission_asset=update.commission_asset,
                    realized_pnl=D(update.realized_pnl or 0),
                    is_maker=bool(update.is_maker),
                    traded_at=update.trade_time or utcnow(),
                )
            )
    order.last_exchange_response = {
        "source": "user_stream",
        "status": update.status,
        "event_time": update.trade_time.isoformat() if update.trade_time else None,
    }
    db.add(
        OrderEvent(
            order_id=order.id,
            event_type="USER_STREAM_UPDATE",
            from_status=previous,
            to_status=order.status,
            payload={"status": update.status, "raw_status": update.status},
        )
    )
    await db.commit()
    return True


async def run_user_stream_forever(
    session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    user_id: uuid.UUID,
    mode: str,
) -> None:
    """Consume the Binance user-data stream for one user/mode.

    Real-time fills/cancels/protection triggers update local order state;
    the periodic REST reconcile stays as the fallback source of truth.
    """
    from aion.exchange.streams import UserDataStream

    while True:
        async with session_factory() as db:
            client = await resolve_live_client(db, settings, user_id, mode)
        if client is None:
            await asyncio.sleep(60)
            continue
        try:
            stream = UserDataStream(client, max_reconnects=1000)
            async for event in stream.user_data_stream():
                if event.order is None:
                    continue
                try:
                    async with session_factory() as db:
                        applied = await _apply_order_update(
                            db, user_id, mode, event.order
                        )
                    if applied and str(event.order.status).upper() == "FILLED":
                        await publish_event(
                            "order",
                            {
                                "event": "stream_fill",
                                "symbol": event.order.symbol,
                                "mode": mode,
                                "filled": str(event.order.cum_filled_qty),
                            },
                            symbol=event.order.symbol,
                        )
                except Exception:  # noqa: BLE001 - one bad event must not kill the stream
                    logger.exception("user stream update failed user=%s", user_id)
        except asyncio.CancelledError:
            await client.aclose()
            raise
        except Exception as exc:  # noqa: BLE001 - reconnect loop
            logger.warning(
                "user data stream interrupted user=%s mode=%s: %s", user_id, mode, exc
            )
        finally:
            with contextlib.suppress(Exception):
                await client.aclose()
        await asyncio.sleep(5)


async def run_streams_forever(
    session_factory: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    """Supervisor: keep one user-data-stream task alive per active live account."""
    tasks: dict[tuple[uuid.UUID, str], asyncio.Task[None]] = {}
    logger.info("user data stream supervisor started")
    while True:
        try:
            async with session_factory() as db:
                rows = (
                    await db.execute(
                        select(ExchangeAccount.user_id, ExchangeAccount.mode).where(
                            ExchangeAccount.is_active.is_(True),
                            ExchangeAccount.mode.in_(LIVE_MODES),
                        )
                    )
                ).all()
            wanted: set[tuple[uuid.UUID, str]] = set()
            for uid, mode in rows:
                if uid is None or mode not in LIVE_MODES:
                    continue
                key = (
                    uid if isinstance(uid, uuid.UUID) else uuid.UUID(str(uid)),
                    str(mode),
                )
                wanted.add(key)
            for key in wanted - tasks.keys():
                tasks[key] = asyncio.create_task(
                    run_user_stream_forever(session_factory, settings, key[0], key[1])
                )
                logger.info("user stream started user=%s mode=%s", *key)
            for key in tasks.keys() - wanted:
                tasks.pop(key).cancel()
        except asyncio.CancelledError:
            for task in tasks.values():
                task.cancel()
            raise
        except Exception:  # noqa: BLE001 - keep the supervisor alive
            logger.exception("user stream supervisor tick failed")
        await asyncio.sleep(60)


__all__ = [
    "LIVE_MODES",
    "close_live_position",
    "ensure_protection",
    "execute_live_entry",
    "reconcile_live_accounts",
    "resolve_live_client",
    "run_reconcile_forever",
    "run_streams_forever",
    "run_user_stream_forever",
]
