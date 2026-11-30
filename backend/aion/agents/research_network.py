"""Multi-Agent Research Network: three-department role sandboxes and six
heterogeneous research laboratories with isolated exploration & blind submission
(PHASE 05 — v2.18-A).

Strict architectural invariants:
* Research agents NEVER read exchange API secrets, modify statistical referee
  thresholds, alter production risk policies, or invoke live order tools.
* Validation agents evaluate blind submissions independently and cannot place orders.
* Execution & Management agents act strictly through the scoped Trading Tool
  Gateway behind the deterministic RiskEngine.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from aion.quant.factor_discovery import evaluate_expression, parse_expression
from aion.quant.qd_archive import (
    QualityDiversityArchive,
    classify_economic_mechanism,
    evaluate_three_layer_deduplication,
)


class Department(StrEnum):
    RESEARCH = "research"
    VALIDATION = "validation"
    EXECUTION_MANAGEMENT = "execution_management"


class Permission(StrEnum):
    READ_MARKET_DATA = "read_market_data"
    READ_RESEARCH_MEMORY = "read_research_memory"
    SUBMIT_BLIND_HYPOTHESIS = "submit_blind_hypothesis"
    RUN_SANDBOX_EXPERIMENT = "run_sandbox_experiment"
    RUN_INDEPENDENT_VALIDATION = "run_independent_validation"
    VETO_PROPOSAL = "veto_proposal"
    QUERY_TRADING_GATEWAY = "query_trading_gateway"
    PROPOSE_SCOPED_ORDER_INTENT = "propose_scoped_order_intent"
    RECORD_POSTMORTEM_ATTRIBUTION = "record_postmortem_attribution"


FORBIDDEN_FOR_ALL_AGENTS = frozenset({
    "read_exchange_api_secret",
    "bypass_risk_engine",
    "modify_production_risk_limits",
    "modify_referee_statistical_thresholds",
    "enable_mainnet_switch",
})


@dataclass(frozen=True, slots=True)
class AgentRoleSpec:
    role: str
    department: Department
    task_category: str
    permissions: frozenset[Permission]
    laboratory: str | None = None


ROLE_REGISTRY: dict[str, AgentRoleSpec] = {
    # --- Research Department (8 specialists) ---
    "market_regime_researcher": AgentRoleSpec(
        role="market_regime_researcher",
        department=Department.RESEARCH,
        task_category="factor_hypothesis",
        permissions=frozenset({
            Permission.READ_MARKET_DATA,
            Permission.READ_RESEARCH_MEMORY,
            Permission.SUBMIT_BLIND_HYPOTHESIS,
        }),
        laboratory="math_statistical_anomaly_lab",
    ),
    "microstructure_orderflow_researcher": AgentRoleSpec(
        role="microstructure_orderflow_researcher",
        department=Department.RESEARCH,
        task_category="factor_hypothesis",
        permissions=frozenset({
            Permission.READ_MARKET_DATA,
            Permission.READ_RESEARCH_MEMORY,
            Permission.SUBMIT_BLIND_HYPOTHESIS,
            Permission.RUN_SANDBOX_EXPERIMENT,
        }),
        laboratory="microstructure_orderflow_lab",
    ),
    "factor_discovery_researcher": AgentRoleSpec(
        role="factor_discovery_researcher",
        department=Department.RESEARCH,
        task_category="complex_math",
        permissions=frozenset({
            Permission.READ_MARKET_DATA,
            Permission.READ_RESEARCH_MEMORY,
            Permission.SUBMIT_BLIND_HYPOTHESIS,
            Permission.RUN_SANDBOX_EXPERIMENT,
        }),
        laboratory="math_statistical_anomaly_lab",
    ),
    "math_statistics_researcher": AgentRoleSpec(
        role="math_statistics_researcher",
        department=Department.RESEARCH,
        task_category="complex_math",
        permissions=frozenset({
            Permission.READ_MARKET_DATA,
            Permission.READ_RESEARCH_MEMORY,
            Permission.SUBMIT_BLIND_HYPOTHESIS,
            Permission.RUN_SANDBOX_EXPERIMENT,
        }),
        laboratory="math_statistical_anomaly_lab",
    ),
    "cross_market_researcher": AgentRoleSpec(
        role="cross_market_researcher",
        department=Department.RESEARCH,
        task_category="factor_hypothesis",
        permissions=frozenset({
            Permission.READ_MARKET_DATA,
            Permission.READ_RESEARCH_MEMORY,
            Permission.SUBMIT_BLIND_HYPOTHESIS,
        }),
        laboratory="cross_market_lead_lag_lab",
    ),
    "alt_data_researcher": AgentRoleSpec(
        role="alt_data_researcher",
        department=Department.RESEARCH,
        task_category="factor_hypothesis",
        permissions=frozenset({
            Permission.READ_MARKET_DATA,
            Permission.READ_RESEARCH_MEMORY,
            Permission.SUBMIT_BLIND_HYPOTHESIS,
        }),
        laboratory="alt_non_traditional_lab",
    ),
    "contrarian_researcher": AgentRoleSpec(
        role="contrarian_researcher",
        department=Department.RESEARCH,
        task_category="adversarial_review",
        permissions=frozenset({
            Permission.READ_MARKET_DATA,
            Permission.READ_RESEARCH_MEMORY,
            Permission.SUBMIT_BLIND_HYPOTHESIS,
        }),
        laboratory="contrarian_adversarial_lab",
    ),
    "strategy_researcher": AgentRoleSpec(
        role="strategy_researcher",
        department=Department.RESEARCH,
        task_category="strategy_research",
        permissions=frozenset({
            Permission.READ_MARKET_DATA,
            Permission.READ_RESEARCH_MEMORY,
            Permission.SUBMIT_BLIND_HYPOTHESIS,
            Permission.RUN_SANDBOX_EXPERIMENT,
        }),
        laboratory="behavioral_sentiment_lab",
    ),
    # --- Validation Department (6 independent auditors) ---
    "data_quality_auditor": AgentRoleSpec(
        role="data_quality_auditor",
        department=Department.VALIDATION,
        task_category="summary_classification",
        permissions=frozenset({Permission.READ_MARKET_DATA, Permission.RUN_INDEPENDENT_VALIDATION, Permission.VETO_PROPOSAL}),
    ),
    "statistical_validator": AgentRoleSpec(
        role="statistical_validator",
        department=Department.VALIDATION,
        task_category="complex_math",
        permissions=frozenset({Permission.READ_MARKET_DATA, Permission.RUN_INDEPENDENT_VALIDATION, Permission.VETO_PROPOSAL}),
    ),
    "backtest_auditor": AgentRoleSpec(
        role="backtest_auditor",
        department=Department.VALIDATION,
        task_category="strategy_research",
        permissions=frozenset({Permission.READ_MARKET_DATA, Permission.RUN_INDEPENDENT_VALIDATION, Permission.VETO_PROPOSAL}),
    ),
    "independent_reproducer": AgentRoleSpec(
        role="independent_reproducer",
        department=Department.VALIDATION,
        task_category="complex_math",
        permissions=frozenset({Permission.READ_MARKET_DATA, Permission.RUN_INDEPENDENT_VALIDATION}),
    ),
    "adversarial_researcher": AgentRoleSpec(
        role="adversarial_researcher",
        department=Department.VALIDATION,
        task_category="adversarial_review",
        permissions=frozenset({Permission.READ_MARKET_DATA, Permission.READ_RESEARCH_MEMORY, Permission.VETO_PROPOSAL}),
    ),
    "cost_capacity_reviewer": AgentRoleSpec(
        role="cost_capacity_reviewer",
        department=Department.VALIDATION,
        task_category="strategy_research",
        permissions=frozenset({Permission.READ_MARKET_DATA, Permission.RUN_INDEPENDENT_VALIDATION, Permission.VETO_PROPOSAL}),
    ),
    # --- Execution & Management Department (6 roles) ---
    "chief_decision": AgentRoleSpec(
        role="chief_decision",
        department=Department.EXECUTION_MANAGEMENT,
        task_category="strategy_research",
        permissions=frozenset({
            Permission.READ_MARKET_DATA,
            Permission.READ_RESEARCH_MEMORY,
            Permission.QUERY_TRADING_GATEWAY,
            Permission.PROPOSE_SCOPED_ORDER_INTENT,
        }),
    ),
    "portfolio_manager": AgentRoleSpec(
        role="portfolio_manager",
        department=Department.EXECUTION_MANAGEMENT,
        task_category="strategy_research",
        permissions=frozenset({Permission.READ_MARKET_DATA, Permission.QUERY_TRADING_GATEWAY}),
    ),
    "trade_execution_decision": AgentRoleSpec(
        role="trade_execution_decision",
        department=Department.EXECUTION_MANAGEMENT,
        task_category="strategy_research",
        permissions=frozenset({Permission.QUERY_TRADING_GATEWAY, Permission.PROPOSE_SCOPED_ORDER_INTENT}),
    ),
    "risk_state_interpreter": AgentRoleSpec(
        role="risk_state_interpreter",
        department=Department.EXECUTION_MANAGEMENT,
        task_category="summary_classification",
        permissions=frozenset({Permission.READ_MARKET_DATA, Permission.QUERY_TRADING_GATEWAY}),
    ),
    "execution_supervisor": AgentRoleSpec(
        role="execution_supervisor",
        department=Department.EXECUTION_MANAGEMENT,
        task_category="summary_classification",
        permissions=frozenset({Permission.QUERY_TRADING_GATEWAY}),
    ),
    "trade_postmortem_reviewer": AgentRoleSpec(
        role="trade_postmortem_reviewer",
        department=Department.EXECUTION_MANAGEMENT,
        task_category="trade_postmortem",
        permissions=frozenset({
            Permission.READ_MARKET_DATA,
            Permission.READ_RESEARCH_MEMORY,
            Permission.RECORD_POSTMORTEM_ATTRIBUTION,
        }),
    ),
}


@dataclass(frozen=True, slots=True)
class LaboratorySpec:
    lab_id: str
    title: str
    economic_mechanism: str
    allowed_leaves: tuple[str, ...]
    allowed_operators: tuple[str, ...]
    allowed_lookbacks: tuple[int, ...]
    paradigm: str


SIX_RESEARCH_LABS: dict[str, LaboratorySpec] = {
    "microstructure_orderflow_lab": LaboratorySpec(
        lab_id="microstructure_orderflow_lab",
        title="微观结构与订单流实验室",
        economic_mechanism="orderbook_flow_imbalance",
        allowed_leaves=("ORDERBOOK_IMBALANCE", "TAKER_FLOW_IMBALANCE", "VOLUME_Z"),
        allowed_operators=("tanh", "sub", "mul", "gate"),
        allowed_lookbacks=(4, 8, 16),
        paradigm="short_horizon_liquidity_and_flow_toxicity",
    ),
    "math_statistical_anomaly_lab": LaboratorySpec(
        lab_id="math_statistical_anomaly_lab",
        title="数学与统计异常实验室",
        economic_mechanism="volatility_regime_breakout",
        allowed_leaves=("VOL_ADJUSTED_MOMENTUM", "VOLATILITY_RATIO", "TREND_EFFICIENCY", "RANGE_POSITION"),
        allowed_operators=("tanh", "abs", "add", "mul", "gate"),
        allowed_lookbacks=(8, 16, 32, 64),
        paradigm="nonlinear_symbolic_and_regime_transition",
    ),
    "behavioral_sentiment_lab": LaboratorySpec(
        lab_id="behavioral_sentiment_lab",
        title="行为与情绪实验室",
        economic_mechanism="mean_reversion_liquidity",
        allowed_leaves=("LONG_SHORT_CROWDING", "RSI_DEVIATION", "MEAN_REVERSION_Z"),
        allowed_operators=("tanh", "neg", "add", "gate"),
        allowed_lookbacks=(8, 16, 32),
        paradigm="crowding_overreaction_and_reversion",
    ),
    "cross_market_lead_lag_lab": LaboratorySpec(
        lab_id="cross_market_lead_lag_lab",
        title="跨市场关系实验室",
        economic_mechanism="momentum_continuation",
        allowed_leaves=("CROSS_ASSET_SPREAD", "MOMENTUM", "EMA_SLOPE", "BREAKOUT_PRESSURE", "VOL_ADJUSTED_MOMENTUM"),
        allowed_operators=("tanh", "sub", "add", "mul"),
        allowed_lookbacks=(8, 16, 32, 64),
        paradigm="cross_asset_propagation_and_term_structure",
    ),
    "alt_non_traditional_lab": LaboratorySpec(
        lab_id="alt_non_traditional_lab",
        title="另类数据与非传统假设实验室",
        economic_mechanism="open_interest_divergence",
        allowed_leaves=("OPEN_INTEREST_DELTA", "FUNDING_Z", "VOLUME_Z"),
        allowed_operators=("tanh", "sub", "mul", "gate"),
        allowed_lookbacks=(8, 16, 32),
        paradigm="derivatives_positioning_and_carry_regime",
    ),
    "contrarian_adversarial_lab": LaboratorySpec(
        lab_id="contrarian_adversarial_lab",
        title="反共识与对抗研究实验室",
        economic_mechanism="liquidation_cascade_exhaustion",
        allowed_leaves=("LIQUIDATION_IMBALANCE", "LONG_SHORT_CROWDING", "FUNDING_Z", "VOLATILITY_RATIO"),
        allowed_operators=("tanh", "neg", "sub", "gate"),
        allowed_lookbacks=(4, 8, 16, 32),
        paradigm="consensus_failure_and_liquidation_fragility",
    ),
}


def check_agent_permission(role: str, action: Permission | str) -> bool:
    """Enforce hard sandbox boundaries across the three departments."""
    act_str = str(action)
    if act_str in FORBIDDEN_FOR_ALL_AGENTS:
        return False
    spec = ROLE_REGISTRY.get(role)
    if spec is None:
        return False
    try:
        perm = Permission(act_str)
    except ValueError:
        return False
    return perm in spec.permissions


def validate_lab_sandbox_expression(lab_id: str, raw_expression: Any) -> tuple[bool, str | None]:
    """Ensure a laboratory only explores within its assigned feature/operator subspace."""
    lab = SIX_RESEARCH_LABS.get(lab_id)
    if lab is None:
        return False, "UNKNOWN_LABORATORY"
    try:
        parsed = parse_expression(raw_expression)
    except ValueError as exc:
        return False, f"INVALID_AST:{exc}"

    violations: list[str] = []

    def _inspect(node: Any) -> None:
        if node.lookback:
            if node.operation not in lab.allowed_leaves:
                violations.append(f"DISALLOWED_LEAF:{node.operation}")
            if node.lookback not in lab.allowed_lookbacks:
                violations.append(f"DISALLOWED_LOOKBACK:{node.lookback}")
        else:
            if node.operation != "scale" and node.operation not in lab.allowed_operators:
                violations.append(f"DISALLOWED_OP:{node.operation}")
            for child in node.arguments:
                _inspect(child)

    _inspect(parsed)
    if violations:
        return False, ";".join(violations)
    return True, None


@dataclass(frozen=True, slots=True)
class BlindLabSubmission:
    lab_id: str
    agent_role: str
    hypothesis: str
    expression: list[Any]
    direction: int  # 1 or -1
    submission_seal: str = field(init=False)

    def __post_init__(self) -> None:
        payload = json.dumps(
            {
                "lab": self.lab_id,
                "expr": self.expression,
                "dir": self.direction,
                "hyp": self.hypothesis,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        object.__setattr__(self, "submission_seal", hashlib.sha256(payload.encode()).hexdigest()[:24])


def generate_isolated_lab_proposals(
    lab_id: str,
    *,
    failed_fingerprints: set[str] | None = None,
) -> list[BlindLabSubmission]:
    """Deterministic fallback generator producing isolated domain-specific blind proposals
    for each of the six laboratories without cross-lab state sharing.
    """
    lab = SIX_RESEARCH_LABS[lab_id]
    blocked = failed_fingerprints or set()
    l0, l1 = lab.allowed_leaves[0], lab.allowed_leaves[min(1, len(lab.allowed_leaves) - 1)]
    lb0 = lab.allowed_lookbacks[0]
    lb1 = lab.allowed_lookbacks[min(1, len(lab.allowed_lookbacks) - 1)]

    primary_op = "gate" if "gate" in lab.allowed_operators else lab.allowed_operators[-1]
    expr_1 = [l0, lb0]
    expr_2 = [primary_op, ["tanh", [l0, lb0]], ["tanh", [l1, lb1]]]

    role_for_lab = next(
        (spec.role for spec in ROLE_REGISTRY.values() if spec.laboratory == lab_id),
        "factor_discovery_researcher",
    )
    out: list[BlindLabSubmission] = []
    for idx, expr in enumerate((expr_1, expr_2)):
        ok, _ = validate_lab_sandbox_expression(lab_id, expr)
        if not ok:
            continue
        canonical = parse_expression(expr).encode()
        fp = hashlib.sha256(json.dumps(canonical, separators=(",", ":")).encode()).hexdigest()[:24]
        if fp in blocked:
            continue
        direction = -1 if lab_id in {"behavioral_sentiment_lab", "contrarian_adversarial_lab"} else 1
        out.append(
            BlindLabSubmission(
                lab_id=lab_id,
                agent_role=role_for_lab,
                hypothesis=f"[{lab.title}] {lab.paradigm} candidate #{idx + 1}",
                expression=canonical,
                direction=direction,
            )
        )
    return out


def run_blind_arena_cycle(
    dataset: Mapping[str, Any],
    *,
    horizon_bars: int = 4,
    peer_datasets: Mapping[str, Mapping[str, Any]] | None = None,
    failed_fingerprints: set[str] | None = None,
    external_submissions: Sequence[BlindLabSubmission] | None = None,
) -> dict[str, Any]:
    """Run an isolated exploration + blind submission + independent validation cycle
    across all six heterogeneous research laboratories.
    """
    from aion.quant.factor_ensemble import detect_market_regime
    from aion.quant.factor_validation import validate_window

    bars = list(dataset.get("bars") or ())
    if not (dataset.get("quality") or {}).get("eligible") or len(bars) < 120:
        return {"status": "BLOCKED_DATA_QUALITY", "submissions": [], "qd_archive": {}}

    split = len(bars) * 7 // 10
    start_after = bars[split - 1]["end"]

    # Step 1: Isolated exploration per lab (no cross-lab visibility).
    sealed_submissions: list[BlindLabSubmission] = list(external_submissions or ())
    if not sealed_submissions:
        for lab_id in SIX_RESEARCH_LABS:
            sealed_submissions.extend(
                generate_isolated_lab_proposals(lab_id, failed_fingerprints=failed_fingerprints)
            )

    # Step 2: Validation Department unseals, checks sandbox compliance, deduplicates
    # across 3 layers, and runs independent OOS + cross-asset reproduction.
    family_size = max(1, len(sealed_submissions))
    seen_peers: list[dict[str, Any]] = []
    qd = QualityDiversityArchive(min_quality_floor=0.02)
    dominant_regime = detect_market_regime(bars[split:])["label"] if len(bars) - split >= 30 else "ALL"

    evaluated: list[dict[str, Any]] = []
    newly_failed_fingerprints: list[str] = []
    lab_stats: dict[str, dict[str, Any]] = {
        lab_id: {"submitted": 0, "validated": 0, "best_oos_rank_ic": 0.0}
        for lab_id in SIX_RESEARCH_LABS
    }

    for sub in sealed_submissions:
        if sub.lab_id in lab_stats:
            lab_stats[sub.lab_id]["submitted"] += 1

        if not check_agent_permission(sub.agent_role, Permission.SUBMIT_BLIND_HYPOTHESIS):
            evaluated.append({
                "seal": sub.submission_seal,
                "lab_id": sub.lab_id,
                "status": "REJECTED_PERMISSION_DENIED",
            })
            continue

        sandbox_ok, violation = validate_lab_sandbox_expression(sub.lab_id, sub.expression)
        if not sandbox_ok:
            evaluated.append({
                "seal": sub.submission_seal,
                "lab_id": sub.lab_id,
                "status": "REJECTED_SANDBOX_VIOLATION",
                "violation": violation,
            })
            continue

        parsed = parse_expression(sub.expression)
        train_series = evaluate_expression(parsed, bars[:split])
        mech = classify_economic_mechanism(
            parsed.encode(),
            declared_mechanism=SIX_RESEARCH_LABS[sub.lab_id].economic_mechanism,
        )
        dedup = evaluate_three_layer_deduplication(
            parsed.encode(),
            train_series,
            seen_peers,
            declared_mechanism=mech,
        )
        if dedup["duplicate"]:
            evaluated.append({
                "seal": sub.submission_seal,
                "lab_id": sub.lab_id,
                "expression": parsed.encode(),
                "economic_mechanism": mech,
                "status": f"DEDUP_REJECTED:{dedup['reason']}",
                "deduplication": dedup,
            })
            continue

        seen_peers.append({
            "name": sub.submission_seal,
            "expression": parsed.encode(),
            "economic_mechanism": mech,
            "series": train_series,
        })

        oos_metrics, _ = validate_window(
            dict(dataset),
            parsed.encode(),
            sub.direction,
            horizon_bars,
            start_after=start_after,
            family_size=family_size,
        )
        replicated = False
        for peer_ds in (peer_datasets or {}).values():
            peer_res, _ = validate_window(
                dict(peer_ds),
                parsed.encode(),
                sub.direction,
                horizon_bars,
                start_after=start_after,
                family_size=family_size,
            )
            if peer_res.get("passed"):
                replicated = True
                break

        primary_passed = bool(oos_metrics.get("passed"))
        has_peers = bool(peer_datasets)
        if primary_passed and has_peers and replicated:
            passed_oos = True
            sub_status = "VALIDATED"
        elif primary_passed and not has_peers:
            # Never mark VALIDATED without same-window peer replication evidence (A15).
            passed_oos = False
            sub_status = "AWAITING_REPLICATION"
        else:
            passed_oos = False
            sub_status = "REJECTED_BY_REFEREE"

        rank_ic = float(oos_metrics.get("rank_ic") or 0.0)
        net_ret = float(oos_metrics.get("net_return_per_interval") or 0.0)

        if passed_oos and sub.lab_id in lab_stats:
            lab_stats[sub.lab_id]["validated"] += 1
        if sub.lab_id in lab_stats:
            lab_stats[sub.lab_id]["best_oos_rank_ic"] = round(
                max(lab_stats[sub.lab_id]["best_oos_rank_ic"], abs(rank_ic)), 6
            )

        if oos_metrics.get("status") == "SCORED" and not primary_passed:
            newly_failed_fingerprints.append(dedup["ast_fingerprint"])

        qd_res = (
            qd.try_insert(
                expression=parsed.encode(),
                economic_mechanism=mech,
                primary_regime=dominant_regime,
                horizon_bars=horizon_bars,
                quality_score=abs(rank_ic),
                novelty_score=dedup["novelty_score"],
                rank_ic=rank_ic,
                net_return=net_ret,
                metadata={"lab_id": sub.lab_id, "seal": sub.submission_seal, "replicated": replicated},
            )
            if passed_oos
            else {"admitted": False, "reason": sub_status}
        )
        evaluated.append({
            "seal": sub.submission_seal,
            "lab_id": sub.lab_id,
            "agent_role": sub.agent_role,
            "hypothesis": sub.hypothesis,
            "expression": parsed.encode(),
            "direction": sub.direction,
            "economic_mechanism": mech,
            "novelty_score": dedup["novelty_score"],
            "oos_validation": oos_metrics,
            "independent_reproduction": replicated,
            "peer_datasets_checked": len(peer_datasets or {}),
            "passed": passed_oos,
            "qd_admission": qd_res,
            "status": sub_status,
        })

    return {
        "status": "COMPLETED",
        "family_size": family_size,
        "submissions": evaluated,
        "laboratory_contributions": lab_stats,
        "failed_fingerprints_archived": newly_failed_fingerprints,
        "qd_archive": qd.snapshot(),
        "execution_enabled": False,
    }
