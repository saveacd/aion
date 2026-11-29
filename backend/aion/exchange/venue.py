"""Multi-market venue adapter contract, strategy risk-budget isolation, and
market-level circuit isolation (PHASE 08 — v2.21).

Preserves the existing ``BinanceFuturesClient`` integration intact (§0.2) by
wrapping it behind the ``ExchangeVenueAdapter`` protocol while enabling clean
extension to Spot and additional derivatives venues without modifying core
research, strategy, or risk modules.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from typing import Any, Protocol

from aion.exchange.symbols import SymbolRules

D = Decimal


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
) -> dict[str, Any]:
    """Partition account exposure & loss budgets across parallel strategies with
    STRICT conservation: ``sum(allocated_exposure) + existing_reserved <= account_max_exposure_usd``.
    """
    available_exposure = max(D("0"), account_max_exposure_usd - existing_reserved_exposure_usd)
    if not requests or available_exposure <= 0 or account_daily_loss_limit_usd <= 0:
        return {
            "account_max_exposure_usd": str(account_max_exposure_usd),
            "available_exposure_usd": str(available_exposure),
            "total_allocated_exposure_usd": "0",
            "total_allocated_daily_loss_usd": "0",
            "allocations": {},
            "blocked": {req.strategy_id: "NO_AVAILABLE_BUDGET" for req in requests},
        }

    eligible: list[StrategyBudgetRequest] = []
    blocked: dict[str, str] = {}
    for req in requests:
        if venue_registry is not None:
            ok, reason = venue_registry.can_open_new_risk(req.venue_id)
            if not ok:
                blocked[req.strategy_id] = reason or "VENUE_ISOLATED"
                continue
        if req.requested_exposure_usd <= 0:
            blocked[req.strategy_id] = "NON_POSITIVE_REQUEST"
            continue
        eligible.append(req)

    if not eligible:
        return {
            "account_max_exposure_usd": str(account_max_exposure_usd),
            "available_exposure_usd": str(available_exposure),
            "total_allocated_exposure_usd": "0",
            "total_allocated_daily_loss_usd": "0",
            "allocations": {},
            "blocked": blocked,
        }

    weights = [max(0.05, float(r.priority_score)) for r in eligible]
    weight_sum = D(str(sum(weights)))

    allocations: dict[str, dict[str, str]] = {}
    total_exp = D("0")
    total_loss = D("0")

    for req, w in zip(eligible, weights, strict=True):
        share = D(str(w)) / weight_sum
        cap_slice = (available_exposure * share).quantize(D("0.01"))
        granted_exp = min(req.requested_exposure_usd, cap_slice)
        loss_slice = (account_daily_loss_limit_usd * share).quantize(D("0.01"))
        total_exp += granted_exp
        total_loss += loss_slice
        allocations[req.strategy_id] = {
            "venue_id": req.venue_id,
            "symbol": req.symbol,
            "budget_share": f"{float(share):.6f}",
            "granted_exposure_usd": str(granted_exp),
            "daily_loss_budget_usd": str(loss_slice),
        }

    return {
        "account_max_exposure_usd": str(account_max_exposure_usd),
        "available_exposure_usd": str(available_exposure),
        "total_allocated_exposure_usd": str(total_exp),
        "total_allocated_daily_loss_usd": str(total_loss),
        "allocations": allocations,
        "blocked": blocked,
    }


DEFAULT_VENUE_ADAPTERS: Mapping[str, ExchangeVenueAdapter] = {
    "binance_usdm": BinanceUsdmVenueAdapter(),
    "binance_spot": BinanceSpotVenueAdapter(),
}
