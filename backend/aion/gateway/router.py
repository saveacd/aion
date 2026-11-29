"""Dynamic Contribution-Aware Model Router (PHASE 05 — v2.18-B).

Extends ``ModelGateway`` routing with:
* Task-category tier assignment (complex_math / strategy_research /
  factor_hypothesis / adversarial_review / summary_classification / trade_postmortem)
* Historical Agent & Laboratory research contribution scoring
* Automatic cross-provider adversarial isolation (preferring a distinct
  provider/model for ``adversarial_review`` when multiple providers exist)
* Budget-aware downgrade & circuit-breaker fallback routing without breaking
  downstream schema contracts.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from aion.gateway.circuit import CircuitBreaker
from aion.gateway.gateway import DEFAULT_ROUTES, Route


@dataclass(slots=True)
class AgentContributionStats:
    role: str
    proposals_submitted: int = 0
    oos_validated_count: int = 0
    marginal_sharpe_sum: float = 0.0
    total_cost_usd: float = 0.0
    failures: int = 0

    @property
    def hit_rate(self) -> float:
        return self.oos_validated_count / self.proposals_submitted if self.proposals_submitted > 0 else 0.0

    @property
    def contribution_score(self) -> float:
        """Bounded [0, 1] empirical research contribution score."""
        if self.proposals_submitted == 0:
            return 0.50  # neutral prior before empirical observations
        per_proposal_sharpe = self.marginal_sharpe_sum / max(1.0, float(self.proposals_submitted))
        raw = (
            0.55 * self.hit_rate
            + 0.35 * max(0.0, min(1.0, per_proposal_sharpe / 0.20))
            - 0.10 * min(1.0, self.failures / max(1, self.proposals_submitted))
        )
        cost_eff = 1.0 / (1.0 + 0.25 * max(0.0, self.total_cost_usd))
        return round(max(0.0, min(1.0, raw * (0.7 + 0.3 * cost_eff))), 6)


@dataclass(frozen=True, slots=True)
class ModelTierCatalog:
    """Ordered model tiers per provider: (high_reasoning, balanced, economical)."""

    high_reasoning: Route
    balanced: Route
    economical: Route


DEFAULT_PROVIDER_TIERS: dict[str, ModelTierCatalog] = {
    "anthropic": ModelTierCatalog(
        high_reasoning=Route("anthropic", "claude-opus-4-1"),
        balanced=Route("anthropic", "claude-sonnet-4-20250514"),
        economical=Route("anthropic", "claude-3-5-haiku-latest"),
    ),
    "openai": ModelTierCatalog(
        high_reasoning=Route("openai", "gpt-5"),
        balanced=Route("openai", "gpt-4.1"),
        economical=Route("openai", "gpt-4.1-mini"),
    ),
}

ROLE_TASK_CATEGORY: dict[str, str] = {
    "chief_decision": "complex_math",
    "math_statistics_researcher": "complex_math",
    "factor_discovery_researcher": "complex_math",
    "statistical_validator": "complex_math",
    "strategy_research": "strategy_research",
    "strategy_researcher": "strategy_research",
    "portfolio_manager": "strategy_research",
    "adversarial_review": "adversarial_review",
    "adversarial_researcher": "adversarial_review",
    "contrarian_researcher": "adversarial_review",
    "learning": "trade_postmortem",
    "trade_postmortem_reviewer": "trade_postmortem",
    "risk_state_interpreter": "summary_classification",
    "data_quality_auditor": "summary_classification",
}


@dataclass(slots=True)
class DynamicModelRouter:
    """Selects optimal (provider, model) routes based on task type, historical
    contribution, budget pressure, and adversarial independence.
    """

    provider_tiers: dict[str, ModelTierCatalog] = field(
        default_factory=lambda: dict(DEFAULT_PROVIDER_TIERS)
    )
    contributions: dict[str, AgentContributionStats] = field(default_factory=dict)
    low_budget_threshold_usd: Decimal = Decimal("0.20")

    def record_outcome(
        self,
        role: str,
        *,
        submitted: int = 0,
        validated: int = 0,
        marginal_sharpe: float = 0.0,
        cost_usd: float = 0.0,
        failed: bool = False,
    ) -> AgentContributionStats:
        stats = self.contributions.setdefault(role, AgentContributionStats(role=role))
        stats.proposals_submitted += max(0, submitted)
        stats.oos_validated_count += max(0, validated)
        stats.marginal_sharpe_sum += marginal_sharpe
        stats.total_cost_usd += max(0.0, cost_usd)
        if failed:
            stats.failures += 1
        return stats

    async def resolve_route(
        self,
        role: str,
        *,
        available_providers: Sequence[str],
        breaker: CircuitBreaker | None = None,
        remaining_budget_usd: Decimal | None = None,
        primary_decision_provider: str | None = None,
        fallback_routes: Mapping[str, Route] | None = None,
    ) -> Route:
        """Select a healthy, budget-compliant Route for ``role``."""
        healthy_providers: list[str] = []
        for prov in available_providers:
            if breaker is None or await breaker.allow(prov):
                healthy_providers.append(prov)
        if not healthy_providers:
            # Let ModelGateway raise CircuitOpen / ProviderNotConfigured deterministically.
            return (fallback_routes or DEFAULT_ROUTES).get(role, Route("anthropic", "claude-sonnet-4-20250514"))

        category = ROLE_TASK_CATEGORY.get(role, "factor_hypothesis")

        # Adversarial roles prefer a distinct provider from primary decision when available (§7.1).
        chosen_provider = healthy_providers[0]
        if (
            category == "adversarial_review"
            and primary_decision_provider
            and len(healthy_providers) >= 2
        ):
            alt = next((p for p in healthy_providers if p != primary_decision_provider), None)
            if alt is not None:
                chosen_provider = alt

        tiers = self.provider_tiers.get(chosen_provider)
        if tiers is None:
            base = (fallback_routes or DEFAULT_ROUTES).get(role)
            if base and base.provider in healthy_providers:
                return base
            return Route(chosen_provider, "default")

        budget_tight = (
            remaining_budget_usd is not None
            and remaining_budget_usd <= self.low_budget_threshold_usd
        )
        if budget_tight:
            return tiers.economical

        contrib = self.contributions.get(role)
        score = contrib.contribution_score if contrib is not None else 0.50

        if category == "summary_classification":
            return tiers.economical
        if category == "trade_postmortem":
            return tiers.balanced if score >= 0.70 else tiers.economical
        if category == "complex_math":
            # Downgrade persistently non-contributing research roles after >=5 dry runs.
            if contrib is not None and contrib.proposals_submitted >= 5 and score < 0.15:
                return tiers.balanced
            return tiers.high_reasoning
        if category in {"strategy_research", "adversarial_review"}:
            return tiers.high_reasoning if score >= 0.75 else tiers.balanced
        # factor_hypothesis: reward high-performing labs with top reasoning tier,
        # throttle persistently failing paths to economical tier.
        if score >= 0.70:
            return tiers.high_reasoning
        if contrib is not None and contrib.proposals_submitted >= 5 and score < 0.15:
            return tiers.economical
        return tiers.balanced

    def leaderboard(self) -> list[dict[str, Any]]:
        rows = [
            {
                "role": s.role,
                "proposals_submitted": s.proposals_submitted,
                "oos_validated_count": s.oos_validated_count,
                "hit_rate": round(s.hit_rate, 4),
                "marginal_sharpe_sum": round(s.marginal_sharpe_sum, 4),
                "total_cost_usd": round(s.total_cost_usd, 4),
                "failures": s.failures,
                "contribution_score": s.contribution_score,
            }
            for s in self.contributions.values()
        ]
        rows.sort(key=lambda r: r["contribution_score"], reverse=True)
        return rows
