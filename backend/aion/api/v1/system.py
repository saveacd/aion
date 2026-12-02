"""System health, status, event feed and emergency controls."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query, Request
from pydantic import Field
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from aion import __version__
from aion.api.deps import (
    AdminUser,
    CurrentUser,
    DbSession,
    SettingsDep,
    record_audit,
    record_system_event,
)
from aion.core.config import TradingMode
from aion.core.db import get_engine
from aion.core.errors import AppError, ErrorCode
from aion.core.redis import ping as redis_ping
from aion.models.account import SystemEvent, TradingControlState
from aion.models.auth import ExchangeAccount
from aion.models.base import utcnow
from aion.schemas.common import AionModel, HealthResponse, ORMModel
from aion.services.events import publish_event

router = APIRouter(prefix="/system", tags=["system"])

ControlActionName = Literal["STOP_NEW_TRADES", "PAUSE_AI", "EMERGENCY_STOP"]


class ExchangeStatus(AionModel):
    mode: str
    credentials_configured: bool
    has_api_key: bool
    has_api_secret: bool
    account_row_active: bool
    permissions_checked: bool


class ControlStateOut(ORMModel):
    stop_new_trades: bool
    pause_ai: bool
    emergency_stop: bool
    emergency_reason: str | None = None
    updated_by: str | None = None
    engaged_at: dt.datetime | None = None
    updated_at: dt.datetime | None = None


class SystemStatus(AionModel):
    app_name: str
    version: str
    environment: str
    debug: bool
    trading_mode: str
    mainnet_unlocked: bool
    database_ok: bool
    redis_ok: bool
    exchange: list[ExchangeStatus] = Field(default_factory=list)
    controls: ControlStateOut | None = None
    checked_at: dt.datetime


class SystemEventOut(ORMModel):
    id: uuid.UUID
    category: str
    level: str
    message: str
    data: dict[str, Any] = Field(default_factory=dict)
    created_at: dt.datetime


class SystemEventList(AionModel):
    items: list[SystemEventOut] = Field(default_factory=list)
    total: int = 0
    limit: int
    offset: int


class ControlRequest(AionModel):
    action: ControlActionName
    enabled: bool = True
    reason: str | None = Field(default=None, max_length=500)


async def _database_ok() -> bool:
    try:
        async with get_engine().connect() as conn:
            await conn.execute(text("SELECT 1"))
    except Exception:  # noqa: BLE001 - health checks must never raise
        return False
    return True


async def _load_controls(db: AsyncSession) -> TradingControlState | None:
    return await db.get(TradingControlState, 1)


@router.get("/health", response_model=HealthResponse)
async def health(settings: SettingsDep, user: CurrentUser) -> HealthResponse:
    return HealthResponse(
        status="ok",
        version=__version__,
        environment=settings.environment.value,
        trading_mode=settings.resolve_trading_mode().value,
        mainnet_unlocked=settings.mainnet_enabled,
        database=await _database_ok(),
        redis=await redis_ping(),
        checked_at=utcnow(),
    )


@router.get("/status", response_model=SystemStatus)
async def status(settings: SettingsDep, db: DbSession, user: CurrentUser) -> SystemStatus:
    stmt = select(ExchangeAccount).where(ExchangeAccount.is_active.is_(True))
    if not user.is_admin:
        stmt = stmt.where(ExchangeAccount.user_id == user.id)
    rows = (await db.execute(stmt)).scalars().all()
    by_mode = {row.mode: row for row in rows}

    exchange: list[ExchangeStatus] = []
    for mode in (TradingMode.TESTNET, TradingMode.MAINNET):
        api_key, api_secret = settings.binance_credentials(mode)
        row = by_mode.get(mode.value)
        exchange.append(
            ExchangeStatus(
                mode=mode.value,
                credentials_configured=bool(api_key and api_secret),
                has_api_key=bool(api_key) or bool(row and row.api_key_enc),
                has_api_secret=bool(api_secret) or bool(row and row.api_secret_enc),
                account_row_active=row is not None,
                permissions_checked=bool(row and row.permissions_checked),
            )
        )

    controls = await _load_controls(db)
    return SystemStatus(
        app_name=settings.app_name,
        version=__version__,
        environment=settings.environment.value,
        debug=settings.debug,
        trading_mode=settings.resolve_trading_mode().value,
        mainnet_unlocked=settings.mainnet_enabled,
        database_ok=await _database_ok(),
        redis_ok=await redis_ping(),
        exchange=exchange,
        controls=ControlStateOut.model_validate(controls) if controls is not None else None,
        checked_at=utcnow(),
    )


@router.get("/events", response_model=SystemEventList)
async def list_events(
    db: DbSession,
    user: CurrentUser,
    category: Annotated[str | None, Query(max_length=32)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> SystemEventList:
    stmt = select(SystemEvent)
    count_stmt = select(func.count()).select_from(SystemEvent)
    if category:
        stmt = stmt.where(SystemEvent.category == category)
        count_stmt = count_stmt.where(SystemEvent.category == category)

    total = int((await db.execute(count_stmt)).scalar_one())
    rows = (
        await db.execute(
            stmt.order_by(SystemEvent.created_at.desc()).limit(limit).offset(offset)
        )
    ).scalars().all()
    return SystemEventList(
        items=[SystemEventOut.model_validate(row) for row in rows],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.post("/controls", response_model=ControlStateOut)
async def set_control(
    payload: ControlRequest,
    request: Request,
    db: DbSession,
    admin: AdminUser,
) -> ControlStateOut:
    state = await _load_controls(db)
    if state is None:
        state = TradingControlState(id=1)
        db.add(state)

    before = {
        "stop_new_trades": bool(state.stop_new_trades),
        "pause_ai": bool(state.pause_ai),
        "emergency_stop": bool(state.emergency_stop),
    }

    now = utcnow()
    if payload.action == "STOP_NEW_TRADES":
        state.stop_new_trades = payload.enabled
    elif payload.action == "PAUSE_AI":
        state.pause_ai = payload.enabled
    else:
        state.emergency_stop = payload.enabled
        state.engaged_at = now if payload.enabled else None
        state.emergency_reason = payload.reason if payload.enabled else None
        if payload.enabled:
            # An emergency halt always blocks new exposure as well.
            state.stop_new_trades = True

    state.updated_by = admin.username

    after = {
        "stop_new_trades": state.stop_new_trades,
        "pause_ai": state.pause_ai,
        "emergency_stop": state.emergency_stop,
        "emergency_reason": state.emergency_reason,
    }

    await record_audit(
        db,
        actor=admin.username,
        action=f"system.control.{payload.action.lower()}",
        target="trading_control_state",
        before=before,
        after=after,
        request=request,
    )
    record_system_event(
        db,
        category="controls",
        level="WARNING" if payload.action == "EMERGENCY_STOP" and payload.enabled else "INFO",
        message=(
            f"{payload.action} {'engaged' if payload.enabled else 'released'}"
            + (f": {payload.reason}" if payload.reason else "")
        ),
        data={"action": payload.action, "enabled": payload.enabled, "by": admin.username},
    )
    await db.commit()

    await publish_event(
        "system.control",
        {"action": payload.action, "enabled": payload.enabled, "reason": payload.reason},
    )
    return ControlStateOut.model_validate(state)


class BudgetItemIn(AionModel):
    strategy_id: str = Field(min_length=1, max_length=96)
    venue_id: str = Field(default="binance_usdm", max_length=48)
    symbol: str = Field(default="BTCUSDT", max_length=32)
    priority_score: float = Field(default=1.0, ge=0.0, le=100.0)
    requested_exposure_usd: float = Field(gt=0.0, le=1_000_000.0)
    current_exposure_usd: float = Field(default=0.0, ge=0.0, le=1_000_000.0)


class BudgetAllocationIn(AionModel):
    mode: TradingMode = TradingMode.PAPER
    account_max_exposure_usd: float = Field(default=3000.0, gt=0.0, le=1_000_000.0)
    account_daily_loss_limit_usd: float = Field(default=100.0, gt=0.0, le=100_000.0)
    existing_reserved_exposure_usd: float = Field(default=0.0, ge=0.0, le=1_000_000.0)
    requests: list[BudgetItemIn] = Field(default_factory=list, max_length=50)


class VenueIsolationRequest(AionModel):
    venue_id: str = Field(min_length=1, max_length=48)
    isolate: bool = True
    reason: str = Field(default="MANUAL_ISOLATION", max_length=128)


@router.get("/observability")
async def get_observability(
    settings: SettingsDep,
    db: DbSession,
    user: CurrentUser,
) -> dict[str, Any]:
    """Production observability snapshot: business gauges, host health, SLO alerts,
    and mainnet canary/takeover runbook (PHASE 07 — v2.20).
    """
    from aion.services.observability import (
        build_release_and_incident_runbook,
        collect_business_metrics,
        evaluate_production_alerts,
    )

    metrics_map = await collect_business_metrics(db)
    alerts = evaluate_production_alerts(metrics_map)
    runbook = build_release_and_incident_runbook(
        mainnet_unlocked=settings.mainnet_enabled,
        current_version=__version__,
        release_frozen=settings.release_frozen,
        canary_cap=settings.mainnet_canary_notional_usd,
    )
    return {
        "status": "critical" if any(a["severity"] == "CRITICAL" for a in alerts) else ("warn" if alerts else "ok"),
        "metrics": metrics_map,
        "alerts": alerts,
        "runbook": runbook,
        "checked_at": utcnow().isoformat(),
    }


@router.get("/venues")
async def get_venues(db: DbSession, user: CurrentUser) -> dict[str, Any]:
    """List multi-market venue adapters, capabilities, and shared market-isolation health (A05)."""
    from aion.exchange.venue import DEFAULT_VENUE_ADAPTERS, load_all_venue_isolation_states

    states = await load_all_venue_isolation_states(db)
    venues: list[dict[str, Any]] = []
    for vid, adapter in sorted(DEFAULT_VENUE_ADAPTERS.items()):
        caps = adapter.capabilities
        st = states.get(vid)
        venues.append({
            "venue_id": caps.venue_id,
            "market_kind": caps.market_kind.value,
            "supports_short": caps.supports_short,
            "supports_leverage": caps.supports_leverage,
            "supports_algo_protection": caps.supports_algo_protection,
            "supports_order_amendment": caps.supports_order_amendment,
            "maker_fee_bps": str(caps.maker_fee_bps),
            "taker_fee_bps": str(caps.taker_fee_bps),
            "isolated": bool(st.isolated) if st else False,
            "isolation_reason": st.reason if st else None,
            "consecutive_errors": int(st.consecutive_errors) if st else 0,
        })
    return {"venues": venues, "count": len(venues)}


@router.post("/venues/isolate")
async def set_venue_isolation(
    payload: VenueIsolationRequest,
    request: Request,
    db: DbSession,
    admin: AdminUser,
) -> dict[str, Any]:
    """Isolate or restore a venue in shared persistent storage (admin-only, A05)."""
    from aion.exchange.venue import set_shared_venue_isolation

    state = await set_shared_venue_isolation(
        db,
        payload.venue_id,
        isolated=payload.isolate,
        reason=payload.reason,
    )
    result = {
        "venue_id": state.venue_id,
        "isolated": state.isolated,
        "reason": state.reason,
        "consecutive_errors": state.consecutive_errors,
    }
    await record_audit(
        db, actor=admin.username, action="system.venue_isolation", target=state.venue_id,
        after=result, request=request,
    )
    await db.commit()
    return result


@router.post("/venues/allocate-budgets")
async def post_allocate_strategy_budgets(
    payload: BudgetAllocationIn,
    db: DbSession,
    user: CurrentUser,
) -> dict[str, Any]:
    """Atomically allocate and persist non-overlapping multi-strategy budgets (A06)."""
    from decimal import Decimal

    from aion.exchange.venue import (
        StrategyBudgetRequest,
        lock_strategy_budget_ledger,
        reserve_strategy_budgets,
    )
    from aion.services.strategy_budgets import strategy_budget_usage

    mode = payload.mode.value
    await lock_strategy_budget_ledger(db, user.id, mode)
    reqs = []
    for item in payload.requests:
        declared = Decimal(str(item.current_exposure_usd))
        # Symbolic strategy labels remain supported for planning; orders carry UUIDs.
        try:
            strategy_id = uuid.UUID(item.strategy_id)
        except ValueError:
            strategy_id = None
        if strategy_id is not None and item.venue_id == "binance_usdm":
            usage = await strategy_budget_usage(
                db, user_id=user.id, mode=mode, strategy_id=strategy_id, symbol=item.symbol.upper(),
            )
            if not usage.verified:
                raise AppError(ErrorCode.CONFLICT, "Strategy order exposure could not be verified.")
            declared = max(declared, usage.exposure)
        reqs.append(StrategyBudgetRequest(
            strategy_id=str(strategy_id) if strategy_id is not None else item.strategy_id,
            venue_id=item.venue_id,
            symbol=item.symbol,
            priority_score=item.priority_score,
            requested_exposure_usd=Decimal(str(item.requested_exposure_usd)),
            current_exposure_usd=declared,
        ))
    result = await reserve_strategy_budgets(
        db,
        reqs,
        account_max_exposure_usd=Decimal(str(payload.account_max_exposure_usd)),
        account_daily_loss_limit_usd=Decimal(str(payload.account_daily_loss_limit_usd)),
        user_scope=str(user.id),
        outside_reserved_exposure_usd=Decimal(str(payload.existing_reserved_exposure_usd)),
        mode=mode,
    )
    await db.commit()
    return {**result, "mode": mode}



@router.get("/venues/strategy-budgets")
async def get_strategy_budgets(
    db: DbSession, settings: SettingsDep, user: CurrentUser,
    mode: TradingMode | None = None,
    limit: int = Query(default=20, ge=1, le=50),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    """Return the caller's allocated and occupied strategy exposure by account mode."""
    from aion.exchange.venue import load_strategy_budget_ledger, read_budget_ledger
    from aion.services.strategy_budgets import strategy_budget_usage

    mode_name = (mode or settings.resolve_trading_mode()).value
    row = await load_strategy_budget_ledger(db, user.id, mode_name)
    try:
        ledger = {} if row is None else read_budget_ledger(row.value)
    except ValueError as exc:
        raise AppError(ErrorCode.CONFLICT, "Strategy budget plan could not be verified.") from exc
    items = []
    for key, plan in sorted(ledger.items())[offset:offset + limit]:
        usage = None
        if plan.get("venue_id") == "binance_usdm" and plan.get("symbol"):
            try:
                strategy_id = uuid.UUID(plan["strategy_id"])
            except (KeyError, ValueError):
                strategy_id = None
            if strategy_id is not None:
                usage = await strategy_budget_usage(
                    db, user_id=user.id, mode=mode_name, strategy_id=strategy_id, symbol=plan["symbol"],
                )
        items.append({
            "key": key,
            "strategy_id": plan.get("strategy_id"),
            "venue_id": plan.get("venue_id"),
            "symbol": plan.get("symbol"),
            "exposure_limit_usd": plan.get("exposure_limit_usd", plan["granted_exposure_usd"]),
            "daily_loss_budget_usd": plan["daily_loss_budget_usd"],
            "occupied_exposure_usd": str(usage.exposure) if usage and usage.verified else None,
            "usage_verified": bool(usage and usage.verified),
        })
    return {"mode": mode_name, "configured": row is not None, "total": len(ledger), "items": items}


class AutonomousLoopTickRequest(AionModel):
    symbol: str = Field(default="BTCUSDT", min_length=3, max_length=32, pattern=r"^[A-Za-z0-9]{3,32}$")
    interval: str = Field(default="15m", pattern=r"^(1m|3m|5m|15m|30m|1h|2h|4h|6h|8h|12h|1d|3d|1w)$")
    horizon_bars: int = Field(default=4, ge=1, le=64)
    venue_id: str = Field(default="binance_usdm", min_length=1, max_length=48)
    run_arena: bool = True
    run_attribution: bool = True


@router.get("/autonomous-loop")
async def get_autonomous_loop_status(
    settings: SettingsDep,
    db: DbSession,
    user: CurrentUser,
    symbol: str = "BTCUSDT",
    interval: str = "15m",
    venue_id: str = "binance_usdm",
) -> dict[str, Any]:
    """Read-only v3.0 six-stage autonomous closed-loop readiness snapshot (PHASE 09)."""
    from aion.services.autonomous_loop import assess_closed_loop_readiness

    return await assess_closed_loop_readiness(
        db,
        settings=settings,
        user_id=user.id,
        symbol=symbol,
        interval=interval,
        venue_id=venue_id,
    )


@router.post("/autonomous-loop/tick")
async def post_autonomous_loop_tick(
    payload: AutonomousLoopTickRequest,
    settings: SettingsDep,
    db: DbSession,
    user: CurrentUser,
) -> dict[str, Any]:
    """Run one bounded v3.0 research-governance-attribution closed-loop tick (PHASE 09).

    Never places live orders or bypasses RiskEngine.
    """
    from aion.services.autonomous_loop import run_autonomous_closed_loop_tick

    return await run_autonomous_closed_loop_tick(
        db,
        settings=settings,
        user_id=user.id,
        symbol=payload.symbol,
        interval=payload.interval,
        horizon_bars=payload.horizon_bars,
        venue_id=payload.venue_id,
        run_arena=payload.run_arena,
        run_attribution=payload.run_attribution,
    )
