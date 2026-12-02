"""Multi-market venue adapter contract, shared market-level circuit isolation,
and conserved multi-strategy risk-budget ledger (PHASE 08 — v2.21, A05 & A06).

Preserves the existing ``BinanceFuturesClient`` integration intact (§0.2) by
wrapping it behind the ``ExchangeVenueAdapter`` protocol while enabling clean
extension to Spot and additional derivatives venues without modifying core
research, strategy, or risk modules.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal
from enum import StrEnum
from typing import Any, Protocol

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from aion.exchange.symbols import SymbolRules

D = Decimal
_VENUE_ISOLATION_PREFIX = "venue.isolation."
_BUDGET_LEDGER_KEY = "venue.budget_ledger"


class MarketKind(StrEnum):
    CRYPTO_USDM_PERP = "CRYPTO_USDM_PERP"
    CRYPTO_SPOT = "CRYPTO_SPOT"
    CRYPTO_COINM_PERP = "CRYPTO_COINM_PERP"


@dataclass(frozen=True, slots=True)
class VenueCapabilities:
    venue_id: str
    market_kind: MarketKind
    supports_short: bool
    supports_leverage: bool
    supports_algo_protection: bool
    supports_order_amendment: bool
    maker_fee_bps: Decimal
    taker_fee_bps: Decimal


class ExchangeVenueAdapter(Protocol):
    """Uniform venue contract so core strategy/risk code stays venue-agnostic."""

    @property
    def capabilities(self) -> VenueCapabilities: ...

    def normalize_symbol(self, symbol: str) -> str: ...

    def quantize_order(
        self, rules: SymbolRules, *, quantity: Decimal, price: Decimal | None = None
    ) -> tuple[Decimal, Decimal | None]: ...


class BinanceUsdmVenueAdapter:
    """Adapter binding AION's battle-tested ``BinanceFuturesClient`` to the
    multi-market venue contract without altering any underlying transport/signing.
    """

    def __init__(self, client: Any | None = None) -> None:
        self.client = client
        self._caps = VenueCapabilities(
            venue_id="binance_usdm",
            market_kind=MarketKind.CRYPTO_USDM_PERP,
            supports_short=True,
            supports_leverage=True,
            supports_algo_protection=True,
            supports_order_amendment=True,
            maker_fee_bps=D("2"),
            taker_fee_bps=D("4"),
        )

    @property
    def capabilities(self) -> VenueCapabilities:
        return self._caps

    def normalize_symbol(self, symbol: str) -> str:
        return symbol.strip().upper().replace("-", "").replace("/", "")

    def quantize_order(
        self, rules: SymbolRules, *, quantity: Decimal, price: Decimal | None = None
    ) -> tuple[Decimal, Decimal | None]:
        q_qty = rules.quantize_qty(quantity)
        q_price = rules.quantize_price(price) if price is not None else None
        return q_qty, q_price


class BinanceSpotVenueAdapter:
    """Secondary venue adapter demonstrating spot market precision & long-only rules."""

    def __init__(self) -> None:
        self._caps = VenueCapabilities(
            venue_id="binance_spot",
            market_kind=MarketKind.CRYPTO_SPOT,
            supports_short=False,
            supports_leverage=False,
            supports_algo_protection=False,
            supports_order_amendment=False,
            maker_fee_bps=D("10"),
            taker_fee_bps=D("10"),
        )

    @property
    def capabilities(self) -> VenueCapabilities:
        return self._caps

    def normalize_symbol(self, symbol: str) -> str:
        return symbol.strip().upper().replace("-", "").replace("/", "")

    def quantize_order(
        self, rules: SymbolRules, *, quantity: Decimal, price: Decimal | None = None
    ) -> tuple[Decimal, Decimal | None]:
        q_qty = rules.quantize_qty(quantity)
        q_price = rules.quantize_price(price) if price is not None else None
        return q_qty, q_price


@dataclass(slots=True)
class VenueHealthState:
    venue_id: str
    isolated: bool = False
    reason: str | None = None
    consecutive_errors: int = 0


class MarketRiskIsolationRegistry:
    """Isolates a degraded market/venue so anomalies in one market never spill
    over into or corrupt healthy markets.
    """

    def __init__(self, *, error_threshold: int = 3) -> None:
        self.error_threshold = max(1, error_threshold)
        self._venues: dict[str, VenueHealthState] = {
            "binance_usdm": VenueHealthState("binance_usdm"),
            "binance_spot": VenueHealthState("binance_spot"),
        }

    def load_states(self, states: Mapping[str, VenueHealthState]) -> None:
        for vid, st in states.items():
            self._venues[vid] = VenueHealthState(
                venue_id=vid,
                isolated=bool(st.isolated),
                reason=st.reason,
                consecutive_errors=int(st.consecutive_errors),
            )

    def record_venue_error(self, venue_id: str, reason: str) -> VenueHealthState:
        state = self._venues.setdefault(venue_id, VenueHealthState(venue_id))
        state.consecutive_errors += 1
        if state.consecutive_errors >= self.error_threshold:
            state.isolated = True
            state.reason = reason
        return state

    def record_venue_healthy(self, venue_id: str) -> VenueHealthState:
        state = self._venues.setdefault(venue_id, VenueHealthState(venue_id))
        state.consecutive_errors = 0
        state.isolated = False
        state.reason = None
        return state

    def can_open_new_risk(self, venue_id: str) -> tuple[bool, str | None]:
        state = self._venues.get(venue_id)
        if state is None:
            return False, "UNKNOWN_VENUE"
        if state.isolated:
            return False, f"VENUE_ISOLATED:{state.reason or 'DEGRADED'}"
        return True, None

    def snapshot(self) -> list[dict[str, Any]]:
        return [
            {
                "venue_id": s.venue_id,
                "isolated": s.isolated,
                "reason": s.reason,
                "consecutive_errors": s.consecutive_errors,
            }
            for s in sorted(self._venues.values(), key=lambda x: x.venue_id)
        ]


# ---------------------------------------------------------------------------
# Shared persistent venue isolation (A05): DB-backed so multi-worker & restarts
# share identical circuit state and entry risk evaluation enforces it directly.
# ---------------------------------------------------------------------------


def _isolation_key(venue_id: str) -> str:
    return f"{_VENUE_ISOLATION_PREFIX}{venue_id.strip().lower()}"


def _parse_isolation_row(venue_id: str, raw: object) -> VenueHealthState:
    if raw is None:
        return VenueHealthState(venue_id)
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("isolated"), bool)
            or type(data.get("consecutive_errors")) is not int
            or data["consecutive_errors"] < 0
        ):
            raise ValueError("Invalid isolation state")
        return VenueHealthState(
            venue_id=venue_id,
            isolated=bool(data.get("isolated", False)),
            reason=str(data["reason"]) if data.get("reason") else None,
            consecutive_errors=int(data.get("consecutive_errors", 0)),
        )
    except (ValueError, TypeError, KeyError):
        # Corrupt state fails closed for safety.
        return VenueHealthState(venue_id, isolated=True, reason="CORRUPT_ISOLATION_STATE", consecutive_errors=3)


async def load_venue_isolation_state(db: Any, venue_id: str) -> VenueHealthState:
    from aion.models.auth import SystemSetting

    row = await db.get(SystemSetting, _isolation_key(venue_id))
    return _parse_isolation_row(venue_id, row.value if row is not None else None)


async def load_all_venue_isolation_states(db: Any) -> dict[str, VenueHealthState]:
    from sqlalchemy import select

    from aion.models.auth import SystemSetting

    states: dict[str, VenueHealthState] = {
        vid: VenueHealthState(vid) for vid in DEFAULT_VENUE_ADAPTERS
    }
    rows = (
        await db.execute(
            select(SystemSetting).where(SystemSetting.key.like(f"{_VENUE_ISOLATION_PREFIX}%"))
        )
    ).scalars().all()
    for row in rows:
        vid = row.key[len(_VENUE_ISOLATION_PREFIX) :]
        if vid:
            states[vid] = _parse_isolation_row(vid, row.value)
    return states


async def _lock_setting(db: Any, key: str, default: dict) -> Any:
    from aion.models.auth import SystemSetting

    await db.execute(
        pg_insert(SystemSetting).values(key=key, value=default).on_conflict_do_nothing(
            index_elements=[SystemSetting.key]
        )
    )
    return (
        await db.execute(
            select(SystemSetting).where(SystemSetting.key == key).with_for_update()
        )
    ).scalar_one()


def _isolation_payload(state: VenueHealthState) -> dict[str, Any]:
    return {
        "venue_id": state.venue_id,
        "isolated": state.isolated,
        "reason": state.reason,
        "consecutive_errors": state.consecutive_errors,
    }


async def save_venue_isolation_state(db: Any, state: VenueHealthState) -> VenueHealthState:
    payload = _isolation_payload(state)
    row = await _lock_setting(db, _isolation_key(state.venue_id), payload)
    row.value = payload
    await db.flush()
    return state


async def set_shared_venue_isolation(
    db: Any,
    venue_id: str,
    *,
    isolated: bool,
    reason: str | None = None,
    error_threshold: int = 3,
) -> VenueHealthState:
    row = await _lock_setting(db, _isolation_key(venue_id), _isolation_payload(VenueHealthState(venue_id)))
    state = _parse_isolation_row(venue_id, row.value)
    if isolated:
        state.consecutive_errors = max(state.consecutive_errors + 1, error_threshold)
        state.isolated = True
        state.reason = reason or "MANUAL_ISOLATION"
    else:
        state.consecutive_errors = 0
        state.isolated = False
        state.reason = None
    row.value = _isolation_payload(state)
    await db.flush()
    return state


async def can_open_new_risk_shared(db: Any, venue_id: str = "binance_usdm") -> tuple[bool, str | None]:
    if venue_id not in DEFAULT_VENUE_ADAPTERS:
        # Check persisted custom venues too; unknown venue fails closed.
        state = await load_venue_isolation_state(db, venue_id)
        if state.isolated:
            return False, f"VENUE_ISOLATED:{state.reason or 'DEGRADED'}"
        return False, "UNKNOWN_VENUE"
    state = await load_venue_isolation_state(db, venue_id)
    if state.isolated:
        return False, f"VENUE_ISOLATED:{state.reason or 'DEGRADED'}"
    return True, None


# ---------------------------------------------------------------------------
# Conserved multi-strategy budget allocation & atomic server-side ledger (A06)
# ---------------------------------------------------------------------------


def allocation_key(strategy_id: str, venue_id: str, symbol: str) -> str:
    """Composite key preventing cross-market/cross-symbol overwrites (A06)."""
    return f"{strategy_id}@{venue_id}:{symbol.strip().upper()}"


@dataclass(frozen=True, slots=True)
class StrategyBudgetRequest:
    strategy_id: str
    venue_id: str
    symbol: str
    priority_score: float
    requested_exposure_usd: Decimal
    current_exposure_usd: Decimal = D("0")


def allocate_multi_strategy_budgets(
    requests: Sequence[StrategyBudgetRequest],
    *,
    account_max_exposure_usd: Decimal,
    account_daily_loss_limit_usd: Decimal,
    venue_registry: MarketRiskIsolationRegistry | None = None,
    existing_reserved_exposure_usd: Decimal = D("0"),
    existing_reserved_daily_loss_usd: Decimal = D("0"),
) -> dict[str, Any]:
    """Partition account exposure & loss budgets across parallel strategies with
    STRICT conservation (A06):
      ``sum(allocated_exposure) + sum(current_exposure) + existing_reserved <= account_max_exposure_usd``
      ``sum(allocated_daily_loss) <= account_daily_loss_limit_usd``
    Uses ``ROUND_DOWN`` to prevent rounding over-allocation and composite
    ``strategy_id@venue_id:symbol`` keys so cross-market allocations never collide.
    """
    total_current_exposure = sum((max(D("0"), req.current_exposure_usd) for req in requests), D("0"))
    available_exposure = max(
        D("0"),
        (account_max_exposure_usd - existing_reserved_exposure_usd - total_current_exposure).quantize(
            D("0.01"), rounding=ROUND_DOWN
        ),
    )
    available_daily_loss = max(
        D("0"),
        (account_daily_loss_limit_usd - existing_reserved_daily_loss_usd).quantize(D("0.01"), rounding=ROUND_DOWN),
    )

    id_counts: dict[str, int] = {}
    for req in requests:
        id_counts[req.strategy_id] = id_counts.get(req.strategy_id, 0) + 1

    def _display_key(req: StrategyBudgetRequest) -> str:
        if id_counts.get(req.strategy_id, 0) > 1:
            return allocation_key(req.strategy_id, req.venue_id, req.symbol)
        return req.strategy_id

    if not requests or available_exposure <= 0 or available_daily_loss <= 0:
        return {
            "account_max_exposure_usd": str(account_max_exposure_usd),
            "existing_reserved_exposure_usd": str(existing_reserved_exposure_usd),
            "total_current_exposure_usd": str(total_current_exposure),
            "available_exposure_usd": str(available_exposure),
            "total_allocated_exposure_usd": "0.00",
            "total_allocated_daily_loss_usd": "0.00",
            "allocations": {},
            "allocations_by_market": {},
            "blocked": {_display_key(req): "NO_AVAILABLE_BUDGET" for req in requests},
        }

    eligible: list[StrategyBudgetRequest] = []
    blocked: dict[str, str] = {}
    seen_keys: set[str] = set()
    for req in requests:
        comp_key = allocation_key(req.strategy_id, req.venue_id, req.symbol)
        disp_key = _display_key(req)
        if comp_key in seen_keys:
            blocked[f"{comp_key}#dup"] = "DUPLICATE_ALLOCATION_KEY"
            continue
        seen_keys.add(comp_key)
        if venue_registry is not None:
            ok, reason = venue_registry.can_open_new_risk(req.venue_id)
            if not ok:
                blocked[disp_key] = reason or "VENUE_ISOLATED"
                continue
        if req.requested_exposure_usd <= 0:
            blocked[disp_key] = "NON_POSITIVE_REQUEST"
            continue
        eligible.append(req)

    if not eligible:
        return {
            "account_max_exposure_usd": str(account_max_exposure_usd),
            "existing_reserved_exposure_usd": str(existing_reserved_exposure_usd),
            "total_current_exposure_usd": str(total_current_exposure),
            "available_exposure_usd": str(available_exposure),
            "total_allocated_exposure_usd": "0.00",
            "total_allocated_daily_loss_usd": "0.00",
            "allocations": {},
            "allocations_by_market": {},
            "blocked": blocked,
        }

    weights = [max(0.05, float(r.priority_score)) for r in eligible]
    weight_sum = D(str(sum(weights)))

    allocations: dict[str, dict[str, str]] = {}
    allocations_by_market: dict[str, dict[str, str]] = {}
    total_exp = D("0.00")
    total_loss = D("0.00")
    remaining_exp = available_exposure
    remaining_loss = available_daily_loss

    for req, w in zip(eligible, weights, strict=True):
        comp_key = allocation_key(req.strategy_id, req.venue_id, req.symbol)
        disp_key = _display_key(req)
        share = D(str(w)) / weight_sum
        cap_slice = (available_exposure * share).quantize(D("0.01"), rounding=ROUND_DOWN)
        req_capped = req.requested_exposure_usd.quantize(D("0.01"), rounding=ROUND_DOWN)
        granted_exp = min(req_capped, cap_slice, remaining_exp)
        loss_slice = min(
            (available_daily_loss * share).quantize(D("0.01"), rounding=ROUND_DOWN),
            remaining_loss,
        )
        remaining_exp -= granted_exp
        remaining_loss -= loss_slice
        total_exp += granted_exp
        total_loss += loss_slice
        entry = {
            "strategy_id": req.strategy_id,
            "venue_id": req.venue_id,
            "symbol": req.symbol.strip().upper(),
            "budget_share": f"{float(share):.6f}",
            "current_exposure_usd": str(max(D("0"), req.current_exposure_usd)),
            "granted_exposure_usd": str(granted_exp),
            "daily_loss_budget_usd": str(loss_slice),
        }
        allocations[disp_key] = entry
        allocations_by_market[comp_key] = entry

    return {
        "account_max_exposure_usd": str(account_max_exposure_usd),
        "existing_reserved_exposure_usd": str(existing_reserved_exposure_usd),
        "total_current_exposure_usd": str(total_current_exposure),
        "available_exposure_usd": str(available_exposure),
        "total_allocated_exposure_usd": str(total_exp),
        "total_allocated_daily_loss_usd": str(total_loss),
        "allocations": allocations,
        "allocations_by_market": allocations_by_market,
        "blocked": blocked,
    }


def _strategy_budget_ledger_key(user_scope: str, mode: str) -> str:
    # Retain the original key for PAPER plans written by older clients.
    suffix = "" if mode == "PAPER" else f".{mode}"
    return f"{_BUDGET_LEDGER_KEY}.{user_scope}{suffix}"


async def lock_strategy_budget_ledger(db: Any, user_scope: str | uuid.UUID, mode: str) -> Any:
    """Serialize allocation and consumption, even before the first plan exists."""
    from aion.models.auth import SystemSetting

    key = _strategy_budget_ledger_key(str(user_scope), mode)
    await db.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(key, 0))))
    return await db.get(SystemSetting, key, populate_existing=True)


async def load_strategy_budget_ledger(db: Any, user_scope: uuid.UUID, mode: str) -> Any:
    from aion.models.auth import SystemSetting

    return await db.get(SystemSetting, _strategy_budget_ledger_key(str(user_scope), mode), populate_existing=True)


async def reserve_strategy_budgets(
    db: Any,
    requests: Sequence[StrategyBudgetRequest],
    *,
    account_max_exposure_usd: Decimal,
    account_daily_loss_limit_usd: Decimal,
    user_scope: str = "global",
    outside_reserved_exposure_usd: Decimal = D("0"),
    mode: str = "PAPER",
) -> dict[str, Any]:
    """Atomically reserve strategy budgets in a DB-backed ledger under row lock (A06)."""
    await lock_strategy_budget_ledger(db, user_scope, mode)
    row = await _lock_setting(db, _strategy_budget_ledger_key(user_scope, mode), {})
    ledger = read_budget_ledger(row.value)

    req_keys = {allocation_key(r.strategy_id, r.venue_id, r.symbol) for r in requests}
    ledger = {key: value for key, value in ledger.items() if key not in req_keys}
    existing_reserved = sum(
        (D(entry.get("exposure_limit_usd", entry["granted_exposure_usd"])) for entry in ledger.values()),
        outside_reserved_exposure_usd,
    )
    existing_daily_loss = sum(
        (D(entry["daily_loss_budget_usd"]) for entry in ledger.values()),
        D("0"),
    )

    states = await load_all_venue_isolation_states(db)
    registry = MarketRiskIsolationRegistry()
    registry.load_states(states)

    result = allocate_multi_strategy_budgets(
        requests,
        account_max_exposure_usd=account_max_exposure_usd,
        account_daily_loss_limit_usd=account_daily_loss_limit_usd,
        venue_registry=registry,
        existing_reserved_exposure_usd=existing_reserved,
        existing_reserved_daily_loss_usd=existing_daily_loss,
    )

    for key, alloc in result["allocations_by_market"].items():
        if D(alloc["granted_exposure_usd"]) > 0:
            alloc["exposure_limit_usd"] = str(D(alloc["current_exposure_usd"]) + D(alloc["granted_exposure_usd"]))
            ledger[key] = alloc
        else:
            ledger.pop(key, None)

    row.value = ledger
    await db.flush()
    result["persisted_reservations"] = ledger
    return result


def read_budget_ledger(raw: object) -> dict[str, dict[str, str]]:
    from decimal import InvalidOperation

    data = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(data, dict):
        raise ValueError("Invalid venue budget ledger")
    for entry in data.values():
        try:
            values = [
                D(entry["granted_exposure_usd"]), D(entry["daily_loss_budget_usd"]),
                D(entry.get("exposure_limit_usd", entry["granted_exposure_usd"])),
            ]
        except (TypeError, KeyError, InvalidOperation) as exc:
            raise ValueError("Invalid venue budget reservation") from exc
        if any(not value.is_finite() or value < 0 for value in values):
            raise ValueError("Invalid venue budget amount")
    return data


async def release_strategy_budget(
    db: Any,
    *,
    strategy_id: str,
    venue_id: str,
    symbol: str,
    user_scope: str = "global",
    mode: str = "PAPER",
) -> bool:
    """Release a reserved budget entry on failure or strategy shutdown (A06)."""
    row = await lock_strategy_budget_ledger(db, user_scope, mode)
    if row is None or not row.value:
        return False
    ledger = read_budget_ledger(row.value)
    key = allocation_key(strategy_id, venue_id, symbol)
    removed = ledger.pop(key, None) is not None
    if removed:
        row.value = {**ledger}
        await db.flush()
    return removed


DEFAULT_VENUE_ADAPTERS: Mapping[str, ExchangeVenueAdapter] = {
    "binance_usdm": BinanceUsdmVenueAdapter(),
    "binance_spot": BinanceSpotVenueAdapter(),
}
