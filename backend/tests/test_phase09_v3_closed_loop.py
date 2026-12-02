"""End-to-end regression tests for PHASE 09 v3.0 autonomous closed-loop & cross-asset factor."""

from __future__ import annotations

import datetime as dt
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from aion.quant.factor_discovery import evaluate_expression, parse_expression
from aion.quant.factors import FactorFormula, compute_series
from aion.services.autonomous_loop import (
    assess_closed_loop_readiness,
    optimize_research_resources,
    run_autonomous_closed_loop_tick,
    save_lab_contributions,
)


def _fake_dataset(symbol: str = "BTCUSDT", eligible: bool = True) -> dict:
    base = dt.datetime(2026, 6, 1, tzinfo=dt.UTC)
    bars = []
    price = 100.0
    for i in range(180):
        price *= 1.001 if i % 2 == 0 else 0.9995
        t = base + dt.timedelta(hours=i)
        bars.append({
            "t": t.isoformat(),
            "end": (t + dt.timedelta(hours=1)).isoformat(),
            "o": f"{price:.4f}",
            "h": f"{price * 1.002:.4f}",
            "l": f"{price * 0.998:.4f}",
            "c": f"{price:.4f}",
            "v": "1000",
        })
    return {
        "dataset_id": f"ds-{symbol}",
        "symbol": symbol,
        "interval": "1h",
        "as_of": (base + dt.timedelta(hours=180)).isoformat(),
        "bars": bars,
        "funding": [],
        "quality": {"eligible": eligible, "issues": [] if eligible else ["GAPS"]},
    }


def test_phase09_cross_asset_spread_factor_is_causal_and_parseable() -> None:
    bars = []
    for i in range(40):
        c = 100.0 * (1.01 ** i)
        peer_c = 100.0 * (1.002 ** i)
        bars.append({"o": c, "h": c * 1.001, "l": c * 0.999, "c": c, "v": 1000.0, "peer_close": peer_c})
    expr = parse_expression(["CROSS_ASSET_SPREAD", 8])
    series = evaluate_expression(expr, bars)
    assert series[:8] == [None] * 8
    assert series[-1] is not None and series[-1] > 0.05

    # Fallback without peer_close stays finite and causal
    no_peer = [{"o": b["o"], "h": b["h"], "l": b["l"], "c": b["c"], "v": b["v"]} for b in bars]
    fallback = compute_series(FactorFormula.CROSS_ASSET_SPREAD, no_peer, 8)
    assert fallback[:8] == [None] * 8
    assert fallback[-1] is not None


def test_phase09_optimize_research_resources_tracks_budget_pressure_and_leaderboard() -> None:
    res = optimize_research_resources(
        lab_contributions={
            "microstructure_orderflow_lab": {"submitted": 4, "validated": 2, "best_oos_rank_ic": 0.07},
            "contrarian_adversarial_lab": {"submitted": 6, "validated": 0, "best_oos_rank_ic": 0.01},
        },
        model_cost_24h_usd=23.5,
        daily_budget_usd=25.0,
    )
    assert res["budget_mode"] == "ECONOMICAL_ONLY"
    assert res["budget_utilization_ratio"] == pytest.approx(0.94, abs=1e-4)
    lb = res["laboratory_leaderboard"]
    assert lb[0]["role"] == "microstructure_orderflow_lab"
    assert lb[0]["contribution_score"] > lb[1]["contribution_score"]


@pytest.mark.asyncio(loop_scope="session")
async def test_phase09_save_lab_contributions_accumulates_across_ticks(db_session) -> None:
    db = db_session
    m1 = await save_lab_contributions(db, {"lab_a": {"submitted": 2, "validated": 1, "best_oos_rank_ic": 0.04}})
    m2 = await save_lab_contributions(db, {"lab_a": {"submitted": 3, "validated": 2, "best_oos_rank_ic": 0.06}})
    assert m1["lab_a"]["submitted"] == 2
    assert m2["lab_a"]["submitted"] == 5
    assert m2["lab_a"]["validated"] == 3
    assert m2["lab_a"]["best_oos_rank_ic"] == pytest.approx(0.06)


@pytest.mark.asyncio
async def test_phase09_closed_loop_tick_completes_all_stages_without_order_bypass() -> None:
    user_id = uuid.uuid4()
    settings = SimpleNamespace(model_daily_budget_usd=25.0, mainnet_enabled=False, market_stale_seconds=90)

    class _FakeDb:
        async def scalar(self, stmt):
            return True if "pg_try_advisory_xact_lock" in str(stmt) else None

        async def execute(self, stmt):
            return None

        async def commit(self):
            return None

    healthy_metrics = {
        "market_staleness_seconds": 5.0,
        "market_staleness_max_seconds": 5.0,
        "market_staleness_by_symbol": {"BTCUSDT": 5.0},
        "model_cost_usd_24h": 3.0,
        "trade_outcomes_total": 12,
        "research_tasks_queued": 1,
        "disk_used_ratio": 0.4,
    }
    fake_arena = {
        "status": "COMPLETED",
        "family_size": 2,
        "submissions": [
            {"seal": "s1", "lab_id": "microstructure_orderflow_lab", "passed": True, "status": "VALIDATED"},
            {"seal": "s2", "lab_id": "behavioral_sentiment_lab", "passed": False, "status": "AWAITING_REPLICATION"},
        ],
        "laboratory_contributions": {
            "microstructure_orderflow_lab": {"submitted": 1, "validated": 1, "best_oos_rank_ic": 0.06},
        },
        "failed_fingerprints_archived": [],
        "execution_enabled": False,
    }

    with (
        patch("aion.services.observability.collect_business_metrics", AsyncMock(return_value=healthy_metrics)),
        patch("aion.exchange.venue.can_open_new_risk_shared", AsyncMock(return_value=(True, None))),
        patch("aion.services.factor_service.freeze_research_dataset", AsyncMock(side_effect=lambda db, s, i, t: _fake_dataset(s, True))),
        patch("aion.services.market_research.research_symbols", return_value=["BTCUSDT", "ETHUSDT"]),
        patch("aion.services.research_lineage.list_failed_fingerprints", AsyncMock(return_value=set())),
        patch("aion.agents.research_network.run_blind_arena_cycle", return_value=fake_arena),
        patch("aion.services.research_lineage.persist_arena_lineage", AsyncMock(return_value={"nodes_recorded": 4, "edges_recorded": 3})),
        patch("aion.services.autonomous_loop.save_lab_contributions", AsyncMock(return_value=fake_arena["laboratory_contributions"])),
        patch("aion.services.strategy_governance.run_champion_challenger_arena", AsyncMock(return_value={"champion": {"healthy": True}, "challengers": [], "recommended_promotion": None})),
        patch("aion.services.learning.attribute_outcomes_and_spawn_research", AsyncMock(return_value={"evaluated_outcomes": 6, "buckets": [], "spawned_task_ids": ["t1"]})),
    ):
        report = await run_autonomous_closed_loop_tick(
            _FakeDb(),
            settings=settings,
            user_id=user_id,
            symbol="BTCUSDT",
            interval="1h",
        )

    assert report["status"] == "COMPLETED"
    assert report["arena"]["validated_count"] == 1
    assert report["arena"]["awaiting_replication_count"] == 1
    assert report["arena"]["lineage_recorded"]["nodes_recorded"] == 4
    assert report["attribution"]["spawned_task_ids"] == ["t1"]
    assert report["resource_optimization"]["budget_mode"] == "NORMAL"
    assert report["safety_invariants"]["risk_engine_enforced"] is True
    assert report["safety_invariants"]["api_secrets_accessible_to_agents"] is False
    assert report["safety_invariants"]["order_placed"] is False


@pytest.mark.asyncio
async def test_phase09_closed_loop_halts_on_critical_alert_or_ineligible_dataset() -> None:
    user_id = uuid.uuid4()
    settings = SimpleNamespace(model_daily_budget_usd=25.0, mainnet_enabled=False, market_stale_seconds=90)

    class _FakeDb:
        async def scalar(self, stmt):
            return True if "pg_try_advisory_xact_lock" in str(stmt) else None

        async def commit(self):
            return None

    critical_metrics = {
        "live_positions_unprotected": 1,
        "market_staleness_seconds": -1.0,
        "model_cost_usd_24h": 1.0,
    }
    with (
        patch("aion.services.observability.collect_business_metrics", AsyncMock(return_value=critical_metrics)),
        patch("aion.exchange.venue.can_open_new_risk_shared", AsyncMock(return_value=(False, "VENUE_ISOLATED"))),
        patch("aion.services.factor_service.freeze_research_dataset", AsyncMock(return_value=_fake_dataset("BTCUSDT", eligible=False))),
        patch("aion.services.learning.attribute_outcomes_and_spawn_research", AsyncMock(return_value={"evaluated_outcomes": 0, "buckets": [], "spawned_task_ids": []})),
    ):
        report = await run_autonomous_closed_loop_tick(
            _FakeDb(),
            settings=settings,
            user_id=user_id,
            symbol="BTCUSDT",
        )

    assert report["status"] == "HALTED_SAFETY_GATE"
    assert "CRITICAL_ALERT:UNPROTECTED_LIVE_POSITION" in report["halt_reasons"]
    assert "DATASET_QUALITY_INELIGIBLE" in report["halt_reasons"]
    assert report["arena"] is None
    assert report["attribution"] is None
    assert report["safety_invariants"]["order_placed"] is False


@pytest.mark.asyncio
async def test_phase09_assess_readiness_reports_six_stages() -> None:
    user_id = uuid.uuid4()
    settings = SimpleNamespace(model_daily_budget_usd=25.0, mainnet_enabled=False, market_stale_seconds=90)

    class _FakeDb:
        async def scalar(self, stmt):
            return True if "pg_try_advisory_xact_lock" in str(stmt) else None

    healthy_metrics = {
        "market_staleness_seconds": 8.0,
        "market_staleness_max_seconds": 8.0,
        "market_staleness_by_symbol": {"BTCUSDT": 8.0},
        "model_cost_usd_24h": 2.0,
        "trade_outcomes_total": 5,
        "research_tasks_queued": 0,
        "disk_used_ratio": 0.35,
    }
    with (
        patch("aion.services.observability.collect_business_metrics", AsyncMock(return_value=healthy_metrics)),
        patch("aion.exchange.venue.can_open_new_risk_shared", AsyncMock(return_value=(True, None))),
        patch("aion.services.research_lineage.query_lineage_graph", AsyncMock(return_value={"node_count": 3, "edge_count": 2, "counts_by_type": {"DATASET": 1}})),
        patch("aion.services.strategy_governance.run_champion_challenger_arena", AsyncMock(return_value={"champion": None, "challengers": []})),
    ):
        snap = await assess_closed_loop_readiness(_FakeDb(), settings=settings, user_id=user_id)

    assert snap["overall_status"] == "READY"
    assert len(snap["stages"]) == 6
    assert snap["safety_invariants"]["risk_engine_enforced"] is True
    assert snap["safety_invariants"]["api_secrets_accessible_to_agents"] is False


@pytest.mark.asyncio
async def test_autonomous_loop_reads_arena_leaderboard_and_winner(monkeypatch) -> None:
    """Ensure PHASE 09 closed loop reads real strategy_governance keys (`leaderboard`, `winner`)."""
    from aion.services import autonomous_loop as loop_mod

    fake_arena = {
        "champion": {"strategy_id": "s1", "name": "ChampV1", "healthy": True},
        "leaderboard": [{"candidate_id": "c1", "name": "ChallengerAlpha", "score": 0.88}],
        "winner": {"candidate_id": "c1", "name": "ChallengerAlpha", "score": 0.88},
    }
    monkeypatch.setattr("aion.services.observability.collect_business_metrics", AsyncMock(return_value={"model_cost_usd_24h": 0.1}))
    monkeypatch.setattr("aion.services.observability.evaluate_production_alerts", lambda _m: [])
    monkeypatch.setattr("aion.exchange.venue.can_open_new_risk_shared", AsyncMock(return_value=(True, None)))
    monkeypatch.setattr("aion.services.research_lineage.query_lineage_graph", AsyncMock(return_value={"node_count": 2, "edge_count": 1, "counts_by_type": {}}))
    monkeypatch.setattr("aion.services.strategy_governance.run_champion_challenger_arena", AsyncMock(return_value=fake_arena))
    monkeypatch.setattr(loop_mod, "load_lab_contributions", AsyncMock(return_value={}))

    snap = await loop_mod.assess_closed_loop_readiness(
        AsyncMock(),
        settings=SimpleNamespace(model_daily_budget_usd=10.0, mainnet_enabled=False, market_stale_seconds=90),
        user_id=uuid.uuid4(),
        symbol="BTCUSDT",
    )
    stage3 = next(s for s in snap["stages"] if s["stage"] == "3_STRATEGY_EVOLUTION_ARENA")
    assert stage3["challengers_count"] == 1
    assert stage3["recommended_promotion"]["name"] == "ChallengerAlpha"


@pytest.mark.asyncio(loop_scope="session")
async def test_closed_loop_respects_global_pause_and_reports_same_halt_in_status(client, auth_headers):
    from aion.core.db import get_sessionmaker
    from aion.models import MarketSnapshot, TradingControlState

    async with get_sessionmaker()() as db:
        db.add(TradingControlState(id=1, pause_ai=True))
        db.add(MarketSnapshot(symbol="BTCUSDT", captured_at=dt.datetime.now(dt.UTC), last_price=100))
        await db.commit()

    path = "/api/v1/system/autonomous-loop"
    snapshot = await client.get(path, headers=auth_headers)
    assert snapshot.status_code == 200, snapshot.text
    assert snapshot.json()["overall_status"] == "BLOCKED"
    assert "AI_PAUSED" in snapshot.json()["stages"][0]["halt_reasons"]
    result = await client.post(f"{path}/tick", headers=auth_headers, json={})
    assert result.status_code == 200, result.text
    assert result.json()["status"] == "HALTED_SAFETY_GATE"
    assert "AI_PAUSED" in result.json()["halt_reasons"]
    assert result.json()["attribution"] is None


@pytest.mark.asyncio(loop_scope="session")
async def test_closed_loop_schedules_one_replayable_research_task_per_closed_bar(client, auth_headers, settings):
    from test_factor_discovery_v216 import candles

    from aion.core.db import get_sessionmaker
    from aion.models import MarketSnapshot, TradingControlState
    from aion.services.research_worker import process_one

    factory = get_sessionmaker()
    now = dt.datetime.now(dt.UTC)
    rows = candles(480)
    shift = now - dt.timedelta(minutes=2) - rows[-1].close_time
    for row in rows:
        row.open_time += shift
        row.close_time += shift
    async with factory() as db:
        db.add_all(rows)
        db.add(MarketSnapshot(symbol="BTCUSDT", captured_at=now, last_price=100))
        await db.commit()

    tick_path = "/api/v1/system/autonomous-loop/tick"
    payload = {"symbol": "BTCUSDT", "interval": "15m", "horizon_bars": 2, "run_attribution": False}
    first = await client.post(tick_path, headers=auth_headers, json=payload)
    assert first.status_code == 200, first.text
    queued = first.json()["market_research_task"]
    assert queued["status"] == "QUEUED"

    again = await client.post(tick_path, headers=auth_headers, json=payload)
    assert again.status_code == 200, again.text
    assert again.json()["market_research_task"] == {"status": "ALREADY_SCHEDULED", "id": queued["id"]}

    async with factory() as db:
        control = TradingControlState(id=1, pause_ai=True)
        db.add(control)
        await db.commit()
        assert await process_one(factory, settings) is False
        control.pause_ai = False
        await db.commit()
    assert await process_one(factory, settings)

    task_path = f"/api/v1/factors/research/tasks/{queued['id']}"
    result = await client.get(task_path, headers=auth_headers)
    assert result.status_code == 200, result.text
    body = result.json()
    assert body["status"] == "SUCCEEDED", body["error"]
    assert body["result"]["trigger"] == "autonomous_market_observation"
    replay = await client.post(f"{task_path}/replay", headers=auth_headers)
    assert replay.status_code == 200, replay.text
    assert replay.json()["match"] is True
