"""Account overview, positions and reconciliation state.

All data comes from persisted exchange snapshots. When no snapshot exists the
endpoint reports ``has_data: false`` instead of inventing numbers.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

from fastapi import APIRouter
from pydantic import Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from aion.api.deps import CurrentUser, DbSession, SettingsDep, scope_to_user
from aion.core.config import TradingMode
from aion.models.account import ReconciliationRun
from aion.models.auth import User
from aion.models.base import utcnow
from aion.schemas.common import AionModel
from aion.schemas.trading import AccountOut, PortfolioOut, PositionOut
from aion.services.trading_tools import get_account_state

router = APIRouter(prefix="/account", tags=["account"])

#: PAPER accounts are only re-marked on trades, so the dashboard would always
#: look stale; refresh them at most once a minute while someone is looking.
PAPER_REFRESH_SECONDS = 60


class AccountOverview(AionModel):
    has_data: bool
    mode: str
    account: AccountOut | None = None
    positions: list[PositionOut] = Field(default_factory=list)
    stale: bool = False


class PositionList(AionModel):
    has_data: bool
    mode: str
    positions: list[PositionOut] = Field(default_factory=list)
    stale: bool = False


class ReconciliationOut(AionModel):
    id: uuid.UUID
    mode: str
    status: str
    started_at: dt.datetime
    finished_at: dt.datetime | None = None
    differences: list[Any] = Field(default_factory=list)
    blocking: bool
    resolved: bool
    notes: str | None = None


class ReconciliationResponse(AionModel):
    has_data: bool
    run: ReconciliationOut | None = None


def _paper_refresh_due(captured_at: dt.datetime | None) -> bool:
    if captured_at is None:
        return True
    return (utcnow() - captured_at).total_seconds() > PAPER_REFRESH_SECONDS


async def _refresh_paper_if_due(
    mode: str, user: User, captured_at: dt.datetime | None
) -> bool:
    """Re-mark a PAPER account against live prices when its snapshot is old."""
    if mode != "PAPER" or not _paper_refresh_due(captured_at):
        return False
    from aion.core.db import get_sessionmaker
    from aion.execution.paper import PaperBroker

    await PaperBroker(get_sessionmaker()).refresh_snapshots(user.id)
    return True


@router.get("/overview", response_model=AccountOverview)
async def overview(
    db: DbSession,
    settings: SettingsDep,
    user: CurrentUser,
    mode: TradingMode | None = None,
) -> AccountOverview:
    mode_name = (mode or settings.resolve_trading_mode()).value
    portfolio = await _account_state_for_dashboard(db, mode_name, user)
    return AccountOverview(
        has_data=portfolio is not None,
        mode=mode_name,
        account=portfolio.account if portfolio else None,
        positions=portfolio.positions if portfolio else [],
        stale=portfolio.account.stale if portfolio else True,
    )


@router.get("/positions", response_model=PositionList)
async def positions(
    db: DbSession,
    settings: SettingsDep,
    user: CurrentUser,
    mode: TradingMode | None = None,
) -> PositionList:
    mode_name = (mode or settings.resolve_trading_mode()).value
    portfolio = await _account_state_for_dashboard(db, mode_name, user)
    rows = portfolio.positions if portfolio else []
    return PositionList(
        has_data=bool(rows),
        mode=mode_name,
        positions=rows,
        stale=bool(rows and portfolio and portfolio.account.stale),
    )


async def _account_state_for_dashboard(
    db: AsyncSession, mode: str, user: User
) -> PortfolioOut | None:
    portfolio = await get_account_state(db, user_id=user.id, mode=mode)
    if await _refresh_paper_if_due(mode, user, portfolio.account.captured_at if portfolio else None):
        portfolio = await get_account_state(db, user_id=user.id, mode=mode)
    return portfolio


@router.get("/reconciliation", response_model=ReconciliationResponse)
async def reconciliation(
    db: DbSession,
    settings: SettingsDep,
    user: CurrentUser,
) -> ReconciliationResponse:
    mode = settings.resolve_trading_mode().value
    stmt = scope_to_user(
        select(ReconciliationRun).where(ReconciliationRun.mode == mode),
        ReconciliationRun.user_id,
        user,
    )
    stmt = stmt.order_by(ReconciliationRun.started_at.desc()).limit(1)
    run = (await db.execute(stmt)).scalar_one_or_none()
    if run is None:
        return ReconciliationResponse(has_data=False, run=None)
    return ReconciliationResponse(
        has_data=True,
        run=ReconciliationOut(
            id=run.id,
            mode=run.mode,
            status=run.status,
            started_at=run.started_at,
            finished_at=run.finished_at,
            differences=list(run.differences or []),
            blocking=run.blocking,
            resolved=run.resolved,
            notes=run.notes,
        ),
    )
