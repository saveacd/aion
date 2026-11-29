"""Three-layer factor deduplication and MAP-Elites Quality–Diversity Archive (v2.16-B).

Enforces diversity across:
1. Expression structure (normalized AST fingerprint & operator-leaf Jaccard distance)
2. Signal behavior (Spearman Rank correlation distance & sign agreement)
3. Economic mechanism taxonomy (8 distinct market mechanisms)

High novelty alone can NEVER substitute for predictive validity: an entry is only
archived or promoted if its independent statistical quality clears the floor.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

ECONOMIC_MECHANISMS = (
    "momentum_continuation",
    "mean_reversion_liquidity",
    "volatility_regime_breakout",
    "funding_carry_crowding",
    "open_interest_divergence",
    "orderbook_flow_imbalance",
    "liquidation_cascade_exhaustion",
    "contrarian_fragility",
)

LEAF_MECHANISM_MAP: dict[str, str] = {
    "MOMENTUM": "momentum_continuation",
    "EMA_SLOPE": "momentum_continuation",
    "TREND_EFFICIENCY": "momentum_continuation",
    "VOL_ADJUSTED_MOMENTUM": "momentum_continuation",
    "MEAN_REVERSION_Z": "mean_reversion_liquidity",
    "RSI_DEVIATION": "mean_reversion_liquidity",
    "RANGE_POSITION": "mean_reversion_liquidity",
    "VOLATILITY_RATIO": "volatility_regime_breakout",
    "BREAKOUT_PRESSURE": "volatility_regime_breakout",
    "VOLUME_Z": "orderbook_flow_imbalance",
    "PRICE_VOLUME_CONFIRMATION": "orderbook_flow_imbalance",
    "ORDERBOOK_IMBALANCE": "orderbook_flow_imbalance",
    "TAKER_FLOW_IMBALANCE": "orderbook_flow_imbalance",
    "FUNDING_Z": "funding_carry_crowding",
    "BASIS_SPREAD": "funding_carry_crowding",
    "OPEN_INTEREST_DELTA": "open_interest_divergence",
    "LONG_SHORT_CROWDING": "contrarian_fragility",
    "LIQUIDATION_IMBALANCE": "liquidation_cascade_exhaustion",
}


def extract_ast_tokens(encoded_expr: Any) -> set[str]:
    """Collect normalized operator and leaf tokens from an encoded AST."""
    tokens: set[str] = set()

    def _walk(node: Any) -> None:
        if isinstance(node, list) and node:
            op = str(node[0])
            if len(node) == 2 and isinstance(node[1], int):
                tokens.add(f"leaf:{op}:{node[1]}")
                tokens.add(f"family:{op}")
            else:
                tokens.add(f"op:{op}")
                for child in node[1:]:
                    if isinstance(child, list):
                        _walk(child)

    _walk(encoded_expr)
    return tokens


def canonical_ast_fingerprint(encoded_expr: Any) -> str:
    payload = json.dumps(encoded_expr, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


def classify_economic_mechanism(
    encoded_expr: Any,
    *,
    declared_mechanism: str | None = None,
) -> str:
    """Infer deterministic economic mechanism tag from AST leaves and operators."""
    if declared_mechanism in ECONOMIC_MECHANISMS:
        return declared_mechanism

    leaves: list[str] = []
    ops: set[str] = set()

    def _collect(node: Any) -> None:
        if isinstance(node, list) and node:
            op = str(node[0])
            if len(node) == 2 and isinstance(node[1], int):
                leaves.append(op)
            else:
                ops.add(op)
                for child in node[1:]:
                    if isinstance(child, list):
                        _collect(child)

    _collect(encoded_expr)
    mechanisms = [LEAF_MECHANISM_MAP.get(leaf, "momentum_continuation") for leaf in leaves]
    if not mechanisms:
        return "momentum_continuation"

    # Prioritize microstructure/derivatives mechanisms when present in hybrid trees.
    priority = (
        "liquidation_cascade_exhaustion",
        "orderbook_flow_imbalance",
        "funding_carry_crowding",
        "open_interest_divergence",
        "contrarian_fragility",
        "volatility_regime_breakout",
        "mean_reversion_liquidity",
        "momentum_continuation",
    )
    if "gate" in ops and len(set(mechanisms)) >= 2 and "contrarian_fragility" not in mechanisms:
        for p in priority[:6]:
            if p in mechanisms:
                return p
    for p in priority:
        if p in mechanisms:
            return p
    return mechanisms[0]


def structural_novelty_distance(expr_a: Any, expr_b: Any) -> float:
    """Jaccard distance in [0, 1] over AST operator/leaf token multisets."""
    if canonical_ast_fingerprint(expr_a) == canonical_ast_fingerprint(expr_b):
        return 0.0
    ta = extract_ast_tokens(expr_a)
    tb = extract_ast_tokens(expr_b)
    union = ta | tb
    if not union:
        return 0.0
    return 1.0 - (len(ta & tb) / len(union))


def _rank(xs: Sequence[float]) -> list[float]:
    order = sorted(range(len(xs)), key=lambda i: xs[i])
    ranks = [0.0] * len(xs)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and abs(xs[order[j + 1]] - xs[order[i]]) <= 1e-12:
            j += 1
        avg = (i + j) / 2.0 + 1.0
        for k in range(i, j + 1):
            ranks[order[k]] = avg
        i = j + 1
    return ranks


def behavioral_distance(series_a: Sequence[float | None], series_b: Sequence[float | None]) -> dict[str, float]:
    """Compute Rank correlation distance and directional sign distance."""
    pairs = [
        (float(a), float(b))
        for a, b in zip(series_a, series_b, strict=False)
        if a is not None and b is not None and math.isfinite(float(a)) and math.isfinite(float(b))
    ]
    if len(pairs) < 8:
        return {"rank_correlation": 0.0, "rank_distance": 1.0, "sign_agreement": 0.5}
    xs = [p[0] for p in pairs]
    ys = [p[1] for p in pairs]
    rx, ry = _rank(xs), _rank(ys)
    mx = math.fsum(rx) / len(rx)
    my = math.fsum(ry) / len(ry)
    vx = math.fsum((x - mx) ** 2 for x in rx)
    vy = math.fsum((y - my) ** 2 for y in ry)
    corr = (
        math.fsum((x - mx) * (y - my) for x, y in zip(rx, ry, strict=True)) / math.sqrt(vx * vy)
        if vx > 1e-12 and vy > 1e-12
        else 0.0
    )
    corr = max(-1.0, min(1.0, corr))
    agree = sum(1 for x, y in pairs if (x >= 0) == (y >= 0)) / len(pairs)
    return {
        "rank_correlation": round(corr, 6),
        "rank_distance": round(1.0 - abs(corr), 6),
        "sign_agreement": round(agree, 6),
    }


def evaluate_three_layer_deduplication(
    candidate_expr: Any,
    candidate_series: Sequence[float | None],
    peers: Sequence[Mapping[str, Any]],
    *,
    declared_mechanism: str | None = None,
    min_rank_distance: float = 0.12,
    same_mechanism_min_rank_distance: float = 0.22,
) -> dict[str, Any]:
    """Check AST structure, behavioral sequence, and economic mechanism redundancy."""
    fp = canonical_ast_fingerprint(candidate_expr)
    mechanism = classify_economic_mechanism(candidate_expr, declared_mechanism=declared_mechanism)

    if not peers:
        return {
            "duplicate": False,
            "reason": None,
            "ast_fingerprint": fp,
            "economic_mechanism": mechanism,
            "novelty_score": 1.0,
            "closest_peer": None,
        }

    min_struct = 1.0
    min_behav = 1.0
    mechanism_collision = False
    duplicate_reason: str | None = None
    closest_peer: str | None = None

    for peer in peers:
        peer_expr = peer.get("expression")
        peer_series = peer.get("series") or ()
        peer_mech = classify_economic_mechanism(peer_expr, declared_mechanism=peer.get("economic_mechanism"))
        s_dist = structural_novelty_distance(candidate_expr, peer_expr) if peer_expr is not None else 1.0
        b_info = behavioral_distance(candidate_series, peer_series)
        b_dist = b_info["rank_distance"]

        if s_dist == 0.0:
            duplicate_reason = "EXACT_AST_DUPLICATE"
            closest_peer = str(peer.get("name") or peer.get("ast_fingerprint") or "peer")
            min_struct = 0.0
            min_behav = 0.0
            break
        if b_dist <= min_rank_distance:
            duplicate_reason = "BEHAVIORAL_SEQUENCE_REDUNDANT"
            closest_peer = str(peer.get("name") or "peer")
            min_behav = min(min_behav, b_dist)
            break
        if peer_mech == mechanism and s_dist < 0.25 and b_dist <= same_mechanism_min_rank_distance:
            duplicate_reason = "ECONOMIC_MECHANISM_AND_BEHAVIOR_REDUNDANT"
            closest_peer = str(peer.get("name") or "peer")
            mechanism_collision = True
            min_behav = min(min_behav, b_dist)
            break

        if peer_mech == mechanism:
            mechanism_collision = True
        if b_dist < min_behav:
            min_behav = b_dist
            closest_peer = str(peer.get("name") or "peer")
        min_struct = min(min_struct, s_dist)

    mech_novelty = 0.35 if mechanism_collision else 1.0
    novelty_score = round(0.35 * min_struct + 0.40 * min_behav + 0.25 * mech_novelty, 6)
    return {
        "duplicate": duplicate_reason is not None,
        "reason": duplicate_reason,
        "ast_fingerprint": fp,
        "economic_mechanism": mechanism,
        "novelty_score": novelty_score,
        "min_structural_distance": round(min_struct, 6),
        "min_behavioral_distance": round(min_behav, 6),
        "closest_peer": closest_peer,
    }


@dataclass(slots=True)
class QDCellEntry:
    niche_key: tuple[str, str, str]  # (economic_mechanism, primary_regime, horizon_bucket)
    ast_fingerprint: str
    expression: Any
    quality_score: float
    novelty_score: float
    rank_ic: float
    net_return: float
    metadata: dict[str, Any] = field(default_factory=dict)


class QualityDiversityArchive:
    """MAP-Elites style archive preserving top-quality factors per mechanism/regime niche."""

    def __init__(self, *, min_quality_floor: float = 0.02) -> None:
        self.min_quality_floor = min_quality_floor
        self._cells: dict[tuple[str, str, str], QDCellEntry] = {}

    @staticmethod
    def horizon_bucket(horizon_bars: int) -> str:
        if horizon_bars <= 4:
            return "short"
        if horizon_bars <= 16:
            return "medium"
        return "long"

    def try_insert(
        self,
        *,
        expression: Any,
        economic_mechanism: str,
        primary_regime: str,
        horizon_bars: int,
        quality_score: float,
        novelty_score: float,
        rank_ic: float,
        net_return: float,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Insert or replace niche elite only if statistical quality clears floor."""
        if not math.isfinite(quality_score) or quality_score < self.min_quality_floor or net_return <= 0.0:
            return {"accepted": False, "reason": "BELOW_QUALITY_OR_NET_RETURN_FLOOR"}

        mech = economic_mechanism if economic_mechanism in ECONOMIC_MECHANISMS else classify_economic_mechanism(expression)
        niche = (mech, str(primary_regime or "ALL").upper(), self.horizon_bucket(horizon_bars))
        fp = canonical_ast_fingerprint(expression)
        incumbent = self._cells.get(niche)
        if incumbent is not None and incumbent.quality_score >= quality_score:
            return {
                "accepted": False,
                "reason": "NICHE_INCUMBENT_STRONGER",
                "niche": list(niche),
                "incumbent_quality": incumbent.quality_score,
            }

        entry = QDCellEntry(
            niche_key=niche,
            ast_fingerprint=fp,
            expression=expression,
            quality_score=round(quality_score, 6),
            novelty_score=round(novelty_score, 6),
            rank_ic=round(rank_ic, 6),
            net_return=round(net_return, 8),
            metadata=dict(metadata or {}),
        )
        self._cells[niche] = entry
        return {
            "accepted": True,
            "replaced_incumbent": incumbent is not None,
            "niche": list(niche),
            "ast_fingerprint": fp,
            "quality_score": entry.quality_score,
        }

    def snapshot(self) -> dict[str, Any]:
        entries = [
            {
                "niche": {
                    "mechanism": e.niche_key[0],
                    "regime": e.niche_key[1],
                    "horizon_bucket": e.niche_key[2],
                },
                "ast_fingerprint": e.ast_fingerprint,
                "expression": e.expression,
                "quality_score": e.quality_score,
                "novelty_score": e.novelty_score,
                "rank_ic": e.rank_ic,
                "net_return": e.net_return,
                "metadata": e.metadata,
            }
            for e in sorted(self._cells.values(), key=lambda x: x.quality_score, reverse=True)
        ]
        mechanisms_covered = sorted({e.niche_key[0] for e in self._cells.values()})
        return {
            "occupied_niches": len(entries),
            "mechanisms_covered": mechanisms_covered,
            "mechanism_coverage_ratio": round(len(mechanisms_covered) / len(ECONOMIC_MECHANISMS), 4),
            "elites": entries,
        }
