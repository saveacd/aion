"""Repeatable datasets, causal discovery and research-task integration."""

from __future__ import annotations

import datetime as dt
import math
from decimal import Decimal as D

import pytest
from sqlalchemy import select

from aion.core.db import get_sessionmaker
from aion.models.market import MarketCandle, MarketCandleRevision, MarketOrderBookSnapshot
from aion.quant.datasets import freeze_candles
from aion.quant.factor_discovery import EXTENDED_VERSION, discover, evaluate_expression, parse_expression
from aion.services.market_ingest import _upsert_candles
from aion.services.research_worker import process_one

START = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)
STEP = dt.timedelta(minutes=15)


def candles(n: int) -> list[MarketCandle]:
    return [
        MarketCandle(symbol="BTCUSDT", interval="15m", open_time=START + i * STEP,
                     close_time=START + (i + 1) * STEP, open=price, high=price + 1,
                     low=price - 1, close=price, volume=D(20) + i % 12, quote_volume=price * 20,
                     is_final=True, source="test")
        for i in range(n)
        for price in (D(str(100 + 3 * math.sin(i / 13) + i / 100)),)
    ]


def test_canonical_expression_is_causal_and_holdout_does_not_select_candidates():
    source = candles(480)
    cutoff = START + 480 * STEP
    dataset = freeze_candles(source + candles(481)[-1:], symbol="BTCUSDT", interval="15m", as_of=cutoff)
    assert len(dataset["bars"]) == 480
    lhs, rhs = ["MOMENTUM", 8], ["VOLUME_Z", 8]
    expression = parse_expression(["mul", lhs, rhs])
    assert expression == parse_expression(["mul", rhs, lhs])
    with pytest.raises(ValueError):
        parse_expression(["exec", lhs])
    with pytest.raises(ValueError):
        parse_expression(["MOMENTUM", -1])
    values = evaluate_expression(expression, dataset["bars"])
    assert evaluate_expression(expression, dataset["bars"][:100]) == values[:100]

    result = discover(dataset, 2)
    assert result["status"] == "COMPLETE"
    assert discover(dataset, 2) == result
    assert any("holdout" in row for row in result["candidates"])
    for row in source[result["holdout_start_index"]:]:
        row.volume *= 2
    altered = freeze_candles(source, symbol="BTCUSDT", interval="15m", as_of=cutoff)
    assert altered["dataset_id"] != dataset["dataset_id"]
    changed = discover(altered, 2)
    assert [r["train_rank_ic"] for r in changed["candidates"]] == [r["train_rank_ic"] for r in result["candidates"]]
    assert [r["expression"] for r in changed["candidates"] if "holdout" in r] == [
        r["expression"] for r in result["candidates"] if "holdout" in r
    ]


@pytest.mark.asyncio(loop_scope="session")
async def test_market_backfill_and_revision(clean_db):
    factory = get_sessionmaker()
    end = START + 3 * STEP
    def raw(index, price):
        opening = int((START + index * STEP).timestamp() * 1000)
        closing = int((START + (index + 1) * STEP).timestamp() * 1000) - 1
        return [opening, str(price), str(price + 1), str(price - 1), str(price),
                "10", closing, "1000", 2]

    async with factory() as db:
        first = await _upsert_candles(db, "BTCUSDT", "15m", [raw(0, 100), raw(2, 100)], end)
        assert first["candles"] == 2
        await db.commit()
        rows = (await db.scalars(select(MarketCandle).order_by(MarketCandle.open_time))).all()
        assert freeze_candles(rows, symbol="BTCUSDT", interval="15m", as_of=end)["quality"]["gaps"][0]["missing"] == 1
        repaired = await _upsert_candles(db, "BTCUSDT", "15m", [raw(0, 101), raw(1, 100), raw(2, 100)], end)
        assert repaired == {"candles": 2, "invalid_candles": 0, "revisions": 1}
        await db.commit()
    async with factory() as db:
        revision = await db.scalar(select(MarketCandleRevision))
        rows = (await db.scalars(select(MarketCandle).order_by(MarketCandle.open_time))).all()
        assert D(revision.previous["close"]) == 100
        assert D(revision.replacement["close"]) == 101
        assert freeze_candles(rows, symbol="BTCUSDT", interval="15m", as_of=end)["quality"]["eligible"]


@pytest.mark.asyncio(loop_scope="session")
async def test_authenticated_research_task_publishes_replayable_results(client, auth_headers, settings):
    factory = get_sessionmaker()
    async with factory() as db:
        db.add_all(candles(480))
        await db.commit()
    path = "/api/v1/factors/research/tasks"
    queued = await client.post(path, headers=auth_headers, json={"symbol": "BTCUSDT", "horizon_bars": 2})
    assert queued.status_code == 202, queued.text
    assert await process_one(factory, settings)
    response = await client.get(f"{path}/{queued.json()['id']}", headers=auth_headers)
    assert response.status_code == 200, response.text
    task = response.json()
    assert task["status"] == "SUCCEEDED", task["error"]
    report = task["result"]
    assert report["discovery"] == discover(report["dataset"], 2)
    assert report["discovery"]["status"] == "COMPLETE"
    replay = await client.post(f"{path}/{queued.json()['id']}/replay", headers=auth_headers)
    assert replay.status_code == 200 and replay.json()["match"]
    listed = (await client.get(path, headers=auth_headers)).json()
    assert "bars" not in listed[0]["result"]["dataset"]
    assert listed[0]["result"]["discovery"]["candidate_count"] > 0


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize(("candle_count", "expected"), [(480, "COMPLETE"), (50, "INSUFFICIENT_NON_OVERLAPPING_LABELS")])
async def test_microstructure_task_can_be_persisted_and_replayed(client, auth_headers, settings, candle_count, expected):
    factory = get_sessionmaker()
    async with factory() as db:
        db.add_all(candles(candle_count))
        db.add(MarketOrderBookSnapshot(
            symbol="BTCUSDT", captured_at=START + dt.timedelta(minutes=5), best_bid=D("99"),
            best_ask=D("101"), spread_bps=D("200"), bid_depth_usd=D("300"),
            ask_depth_usd=D("100"), imbalance_ratio=D("0.5"),
        ))
        await db.commit()
    path = "/api/v1/factors/research/tasks"
    queued = await client.post(path, headers=auth_headers, json={"symbol": "BTCUSDT", "horizon_bars": 2})
    assert queued.status_code == 202, queued.text
    assert await process_one(factory, settings)
    task_path = f"{path}/{queued.json()['id']}"
    task = (await client.get(task_path, headers=auth_headers)).json()
    assert task["status"] == "SUCCEEDED", task["error"]
    assert D(task["result"]["dataset"]["bars"][0]["orderbook_imbalance"]) == D("0.5")
    assert task["result"]["discovery"]["status"] == expected
    replay = await client.post(f"{task_path}/replay", headers=auth_headers)
    assert replay.status_code == 200, replay.text
    assert replay.json()["algorithm_version"] == EXTENDED_VERSION
    assert replay.json()["match"]


@pytest.mark.asyncio(loop_scope="session")
async def test_snapshot_failure_does_not_wedge_worker_queue(client, auth_headers, settings, monkeypatch):
    from aion.services import factor_service

    path = "/api/v1/factors/research/tasks"
    queued = await client.post(path, headers=auth_headers, json={"symbol": "BTCUSDT", "horizon_bars": 2})
    assert queued.status_code == 202, queued.text

    async def failed_snapshot(*args, **kwargs):
        raise OSError("simulated snapshot failure")

    monkeypatch.setattr(factor_service, "freeze_research_dataset", failed_snapshot)
    factory = get_sessionmaker()
    for _ in range(3):
        assert await process_one(factory, settings) is True
    assert await process_one(factory, settings) is False

    task = (await client.get(f"{path}/{queued.json()['id']}", headers=auth_headers)).json()
    assert task["status"] == "FAILED"
    assert task["attempts"] == 3


@pytest.mark.asyncio(loop_scope="session")
async def test_point_in_time_benchmark_and_trade_features_survive_runtime_conversion(db_session):
    from aion.models.market import MarketAggTrade
    from aion.quant.datasets import restore_candles
    from aion.quant.strategy_research import as_backtest_candles
    from aion.services.factor_service import freeze_research_dataset

    primary = candles(40)
    peers = [
        MarketCandle(
            symbol="ETHUSDT", interval="15m", open_time=bar.open_time,
            close_time=bar.close_time, open=D(100 + index), high=D(101 + index),
            low=D(99 + index), close=D(100 + index), volume=D(30), quote_volume=D(3000),
            is_final=True, source="test",
        )
        for index, bar in enumerate(primary)
    ]
    peers[37].close_time += dt.timedelta(seconds=1)
    db_session.add_all([*primary, *peers])
    for index, bar in enumerate(primary):
        db_session.add(MarketAggTrade(
            symbol="BTCUSDT", agg_trade_id=index, price=D(100), quantity=D(3), quote_quantity=D(300),
            is_buyer_maker=True, traded_at=bar.open_time + dt.timedelta(minutes=5),
        ))
    await db_session.commit()

    snapshot = await freeze_research_dataset(db_session, "BTCUSDT", "15m", primary[-1].close_time)
    assert snapshot["bars"][38]["peer_symbol"] == "ETHUSDT"
    assert D(snapshot["bars"][38]["peer_close"]) == D(138)
    assert "peer_close" not in snapshot["bars"][37]
    restored = as_backtest_candles(restore_candles(snapshot))
    assert restored[38].features["peer_symbol"] == "ETHUSDT"

    cross = parse_expression(["CROSS_ASSET_SPREAD", 8])
    flow = parse_expression(["TAKER_FLOW_IMBALANCE", 8])
    assert evaluate_expression(cross, restored) == evaluate_expression(cross, snapshot["bars"])
    assert evaluate_expression(cross, restored)[37] is None
    assert evaluate_expression(flow, restored)[-1] == -1.0


def test_missing_frozen_factor_does_not_fall_back_to_a_new_factor():
    from types import SimpleNamespace

    from aion.quant.strategy_research import as_backtest_candles, build_frozen_signal_series

    alternatives = [
        SimpleNamespace(factor_name=f"other-{lookback}", formula="MOMENTUM", direction="POSITIVE", lookback_bars=lookback)
        for lookback in (8, 16)
    ]
    rows = as_backtest_candles(candles(40))
    assert build_frozen_signal_series({}, alternatives, rows)
    assert not build_frozen_signal_series({"factor_weights": {"missing": 1}}, alternatives, rows)
    assert not build_frozen_signal_series({"factor_names": ["missing"]}, alternatives, rows)
