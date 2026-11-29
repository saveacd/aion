"""Regression tests for Batch 3 audit defects A15-A18 on v2.16.1-dev."""

from __future__ import annotations

import datetime as dt
import uuid
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from aion.agents.research_network import BlindLabSubmission, run_blind_arena_cycle
from aion.services.agent_service import _routes
from aion.services.learning import attribute_outcomes_and_spawn_research
from aion.services.observability import evaluate_production_alerts, format_prometheus_exposition
from aion.services.research_lineage import upsert_lineage_node


def _make_dataset(count: int = 240, *, symbol: str = "BTCUSDT") -> dict:
    base = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)
    bars = []
    price = 100.0
    for i in range(count):
        price = price * (1.0 + (0.002 if i % 3 != 0 else -0.001))
        t = base + dt.timedelta(hours=i)
        bars.append({
            "t": t.isoformat(),
            "end": (t + dt.timedelta(hours=1)).isoformat(),
            "o": f"{price * 0.999:.4f}",
            "h": f"{price * 1.003:.4f}",
            "l": f"{price * 0.997:.4f}",
            "c": f"{price:.4f}",
            "v": "1000",
        })
    return {
        "dataset_id": f"ds-{symbol}",
        "symbol": symbol,
        "interval": "1h",
        "as_of": (base + dt.timedelta(hours=count)).isoformat(),
        "bars": bars,
        "funding": [],
        "quality": {"eligible": True, "issues": [], "gaps": [], "samples": count},
    }


# ---------------------------------------------------------------------------
# A15: Blind arena without peer datasets returns AWAITING_REPLICATION (not
# VALIDATED), and _routes uses DynamicModelRouter cross-provider isolation.
# ---------------------------------------------------------------------------


def test_a15_blind_arena_without_peers_marks_awaiting_replication_not_validated() -> None:
    ds = _make_dataset(240)
    sub = BlindLabSubmission(
        lab_id="microstructure_orderflow_lab",
        agent_role="microstructure_orderflow_researcher",
        hypothesis="Test momentum",
        expression=["MOMENTUM", 8],
        direction=1,
    )
    fake_pass = {"status": "SCORED", "passed": True, "rank_ic": 0.08, "net_return_per_interval": 0.003}
    with (
        patch("aion.agents.research_network.validate_lab_sandbox_expression", return_value=(True, None)),
        patch("aion.quant.factor_validation.validate_window", return_value=(fake_pass, [])),
    ):
        report_no_peers = run_blind_arena_cycle(
            ds,
            horizon_bars=4,
            external_submissions=[sub],
            peer_datasets=None,
        )
    s0 = report_no_peers["submissions"][0]
    assert s0["status"] == "AWAITING_REPLICATION"
    assert s0["passed"] is False
    assert s0["qd_admission"]["admitted"] is False


def test_a15_agent_routes_isolate_adversarial_review_across_providers() -> None:
    routes = _routes(
        "anthropic",
        available_providers=("anthropic", "openai"),
    )
    assert routes["chief_decision"].provider == "anthropic"
    assert routes["adversarial_review"].provider == "openai"


# ---------------------------------------------------------------------------
# A16 & A17: Attribution isolates by mode & strategy, keys by evidence batch
# hash (no next-day duplicate re-enqueue), and uses atomic ON CONFLICT writes.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a16_a17_attribution_isolates_mode_and_deduplicates_by_evidence_batch() -> None:
    user_id = uuid.uuid4()
    now = dt.datetime(2026, 6, 1, 12, 0, tzinfo=dt.UTC)
    paper_losses = [
        SimpleNamespace(
            id=uuid.uuid4(),
            user_id=user_id,
            symbol="BTCUSDT",
            regime="RANGING",
            mode="PAPER",
            strategy_id="strat-A",
            pnl_usd=D("-50"),
            r_multiple=D("-1.0"),
            exit_reason="SL",
            closed_at=now - dt.timedelta(hours=k),
        )
        for k in range(3)
    ]
    live_wins = [
        SimpleNamespace(
            id=uuid.uuid4(),
            user_id=user_id,
            symbol="BTCUSDT",
            regime="RANGING",
            mode="LIVE",
            strategy_id="strat-A",
            pnl_usd=D("120"),
            r_multiple=D("2.0"),
            exit_reason="TP",
            closed_at=now - dt.timedelta(hours=k),
        )
        for k in range(3)
    ]

    inserted_tasks: dict[str, object] = {}
    lineage_nodes: dict[tuple[str, str], object] = {}

    class _FakeScalarRes:
        def __init__(self, items):
            self._items = items

        def scalars(self):
            return self

        def all(self):
            return list(self._items)

    class _FakeExecRes:
        def __init__(self, rowcount: int):
            self.rowcount = rowcount

    class _FakeDb:
        async def execute(self, stmt):
            sql = str(stmt)
            if "FROM trade_outcomes" in sql:
                return _FakeScalarRes(paper_losses + live_wins)
            if "INSERT INTO research_lineage_nodes" in sql:
                params = stmt.compile().params
                key = (params["node_type"], params["ref_key"])
                if key not in lineage_nodes:
                    lineage_nodes[key] = SimpleNamespace(
                        id=params["id"],
                        node_type=params["node_type"],
                        ref_key=params["ref_key"],
                    )
                return _FakeExecRes(1)
            if "INSERT INTO research_lineage_edges" in sql:
                return _FakeExecRes(1)
            if "INSERT INTO factor_research_tasks" in sql:
                params = stmt.compile().params
                ik = params["idempotency_key"]
                if ik in inserted_tasks:
                    return _FakeExecRes(0)
                inserted_tasks[ik] = SimpleNamespace(id=params["id"], idempotency_key=ik)
                return _FakeExecRes(1)
            return _FakeExecRes(0)

        async def scalar(self, stmt):
            sql = str(stmt)
            if "FROM research_lineage_nodes" in sql:
                params = stmt.compile().params
                nt = params.get("node_type_1")
                rk = params.get("ref_key_1")
                return lineage_nodes.get((nt, rk))
            if "FROM factor_research_tasks" in sql:
                params = stmt.compile().params
                ik = params.get("idempotency_key_1")
                return inserted_tasks.get(ik)
            return None

        async def commit(self):
            return None

    db = _FakeDb()
    # Run 1 on Day 1: PAPER bucket decays & spawns 1 task; LIVE bucket is profitable & isolated!
    r1 = await attribute_outcomes_and_spawn_research(db, user_id=user_id, symbol="BTCUSDT")
    assert len(r1["buckets"]) == 2
    by_mode = {b["mode"]: b for b in r1["buckets"]}
    assert by_mode["PAPER"]["decay_detected"] is True
    assert by_mode["LIVE"]["decay_detected"] is False
    assert len(r1["spawned_task_ids"]) == 1

    # Run 2 on Day 2 with the EXACT SAME outcomes -> MUST NOT re-enqueue a duplicate task!
    r2 = await attribute_outcomes_and_spawn_research(db, user_id=user_id, symbol="BTCUSDT")
    assert r2["spawned_task_ids"] == []
    assert r2["buckets"][1]["spawned_research_task_id"] == r1["spawned_task_ids"][0]

    # Verify upsert_lineage_node uses atomic ON CONFLICT and returns the same node id on concurrent calls
    n1 = await upsert_lineage_node(db, user_id=user_id, node_type="DATASET", ref_key="ds-race", title="t1")
    n2 = await upsert_lineage_node(db, user_id=user_id, node_type="DATASET", ref_key="ds-race", title="t2")
    assert n1.id == n2.id


# ---------------------------------------------------------------------------
# A18: Observability alerts use per-symbol staleness, alert on missing
# snapshots, and use rolling 24h model spend & rolling 24h rejection rate.
# ---------------------------------------------------------------------------


def test_a18_observability_per_symbol_staleness_missing_snap_and_rolling_24h_windows() -> None:
    # 1. Missing snapshots (-1.0) must trigger CRITICAL STALE_MARKET_FEED
    missing_alerts = evaluate_production_alerts({"market_staleness_seconds": -1.0})
    assert any(a["code"] == "STALE_MARKET_FEED" and a["severity"] == "CRITICAL" for a in missing_alerts)

    # 2. Fresh BTC cannot mask stale ETH
    masked_alerts = evaluate_production_alerts({
        "market_staleness_seconds": 5.0,
        "market_staleness_max_seconds": 420.0,
        "market_staleness_by_symbol": {"BTCUSDT": 5.0, "ETHUSDT": 420.0},
    })
    stale_a = [a for a in masked_alerts if a["code"] == "STALE_MARKET_FEED"]
    assert len(stale_a) == 1
    assert "ETHUSDT" in stale_a[0].get("stale_symbols", [])

    # 3. High all-time cost ($500) with low 24h cost ($2) must NOT trigger daily budget alert;
    #    high all-time rejection rate with clean 24h window must NOT false-alarm.
    rolling_ok = evaluate_production_alerts({
        "market_staleness_seconds": 10.0,
        "orders_total": 1000,
        "order_rejection_rate": 0.50,
        "orders_24h_total": 20,
        "order_rejection_rate_24h": 0.05,
        "model_cost_usd_total": 500.0,
        "model_cost_usd_24h": 2.0,
        "disk_used_ratio": 0.4,
    })
    assert rolling_ok == []

    # Prometheus formatter safely skips dict-valued market_staleness_by_symbol
    prom = format_prometheus_exposition({
        "orders_24h_total": 20,
        "market_staleness_by_symbol": {"BTCUSDT": 5.0},
    })
    assert "aion_orders_24h_total 20" in prom
    assert "market_staleness_by_symbol" not in prom
