"""Tests for PHASE 02 (v2.15-B) Market Microstructure & Data Quality Scorecard
and PHASE 03 (v2.16-B) Extended Factor DSL, Three-Layer Deduplication, and QD Archive.
"""

from __future__ import annotations

import datetime as dt
import math
from decimal import Decimal as D

import pytest

from aion.core.db import get_sessionmaker
from aion.models.market import MarketCandle, MarketSnapshot
from aion.quant.data_quality import build_data_quality_scorecard, evaluate_clock_skew
from aion.quant.datasets import freeze_candles
from aion.quant.factor_discovery import discover_extended, evaluate_expression, parse_expression
from aion.quant.qd_archive import (
    QualityDiversityArchive,
    classify_economic_mechanism,
    evaluate_three_layer_deduplication,
)
from aion.services.market_ingest import (
    ingest_agg_trades_payload,
    ingest_liquidations_payload,
    ingest_long_short_payload,
    ingest_orderbook_payload,
)

START = dt.datetime(2026, 2, 1, tzinfo=dt.UTC)
STEP = dt.timedelta(minutes=15)


def _make_candles(n: int = 360) -> list[MarketCandle]:
    rows: list[MarketCandle] = []
    for i in range(n):
        p = D(f"{100.0 + 4.0 * math.sin(i / 11.0) + i * 0.03:.4f}")
        rows.append(
            MarketCandle(
                symbol="BTCUSDT",
                interval="15m",
                open_time=START + i * STEP,
                close_time=START + (i + 1) * STEP - dt.timedelta(milliseconds=1),
                open=p,
                high=p + D("0.8"),
                low=p - D("0.8"),
                close=p + D("0.2"),
                volume=D("500") + D(str(i % 25)),
                quote_volume=(p + D("0.2")) * D("500"),
                is_final=True,
                source="binance",
            )
        )
    return rows


def test_clock_skew_and_data_quality_scorecard() -> None:
    now = START + 360 * STEP
    ok_skew = evaluate_clock_skew(now - dt.timedelta(milliseconds=400), now)
    assert ok_skew.severity == "OK" and ok_skew.within_tolerance is True

    crit_skew = evaluate_clock_skew(now - dt.timedelta(seconds=45), now)
    assert crit_skew.severity == "CRITICAL" and crit_skew.within_tolerance is False

    candles = _make_candles(120)
    as_of = candles[-1].open_time + STEP + dt.timedelta(seconds=10)
    card = build_data_quality_scorecard(
        candles,
        interval_seconds=900,
        as_of=as_of,
        exchange_time=as_of,
        microstructure_counts={
            "orderbook_snapshots": 10,
            "agg_trades": 200,
            "liquidations": 3,
            "long_short_ratios": 24,
        },
    )
    assert card["score"] >= 95.0
    assert card["grade"] == "A"
    assert card["research_eligible"] is True
    assert card["trading_eligible"] is True

    # Inject gap + clock skew -> research_eligible and trading_eligible become False!
    gapped = candles[:40] + candles[45:]
    bad_card = build_data_quality_scorecard(
        gapped,
        interval_seconds=900,
        as_of=as_of,
        exchange_time=as_of - dt.timedelta(seconds=60),
    )
    assert bad_card["grade"] == "BLOCKED"
    assert bad_card["research_eligible"] is False
    assert bad_card["trading_eligible"] is False


def test_extended_dsl_three_layer_deduplication_and_qd_archive() -> None:
    candles = _make_candles(360)
    cutoff = START + 360 * STEP
    micro = {
        c.open_time.astimezone(dt.UTC).isoformat(): {
            "orderbook_imbalance": f"{0.35 * math.sin(idx / 9.0):.6f}",
            "funding_rate": f"{0.0001 * math.cos(idx / 15.0):.8f}",
            "open_interest": f"{10000 + idx * 12:.2f}",
            "long_short_ratio": f"{1.1 + 0.2 * math.sin(idx / 14.0):.4f}",
        }
        for idx, c in enumerate(candles)
    }
    dataset = freeze_candles(
        candles,
        symbol="BTCUSDT",
        interval="15m",
        as_of=cutoff,
        microstructure_by_bar=micro,
    )
    assert dataset["quality"]["eligible"] is True

    expr = parse_expression(["sub", ["tanh", ["ORDERBOOK_IMBALANCE", 8]], ["tanh", ["FUNDING_Z", 16]]])
    vals = evaluate_expression(expr, dataset["bars"])
    assert len(vals) == 360
    assert classify_economic_mechanism(expr.encode()) == "orderbook_flow_imbalance"

    # Three-layer deduplication catches exact AST and near-identical behavior.
    dup = evaluate_three_layer_deduplication(
        expr.encode(),
        vals[:200],
        [{"name": "p1", "expression": expr.encode(), "series": vals[:200]}],
    )
    assert dup["duplicate"] is True
    assert dup["reason"] == "EXACT_AST_DUPLICATE"

    # QD Archive strictly blocks negative net return even when novelty == 1.0!
    qd = QualityDiversityArchive(min_quality_floor=0.02)
    rejected = qd.try_insert(
        expression=["ORDERBOOK_IMBALANCE", 8],
        economic_mechanism="orderbook_flow_imbalance",
        primary_regime="TRENDING",
        horizon_bars=4,
        quality_score=0.08,
        novelty_score=1.0,
        rank_ic=0.08,
        net_return=-0.001,
    )
    assert rejected["accepted"] is False

    accepted_1 = qd.try_insert(
        expression=["ORDERBOOK_IMBALANCE", 8],
        economic_mechanism="orderbook_flow_imbalance",
        primary_regime="TRENDING",
        horizon_bars=4,
        quality_score=0.05,
        novelty_score=0.9,
        rank_ic=0.05,
        net_return=0.002,
    )
    accepted_2 = qd.try_insert(
        expression=["FUNDING_Z", 16],
        economic_mechanism="funding_carry_crowding",
        primary_regime="RANGING",
        horizon_bars=12,
        quality_score=0.06,
        novelty_score=0.85,
        rank_ic=-0.06,
        net_return=0.003,
    )
    assert accepted_1["accepted"] is True and accepted_2["accepted"] is True
    snap = qd.snapshot()
    assert snap["occupied_niches"] == 2
    assert set(snap["mechanisms_covered"]) == {"orderbook_flow_imbalance", "funding_carry_crowding"}

    # Controlled LLM seed synergy: valid AST accepted, unsafe AST rejected, referee stays deterministic.
    ext = discover_extended(
        dataset,
        4,
        llm_seed_expressions=[
            ["gate", ["ORDERBOOK_IMBALANCE", 8], ["neg", ["FUNDING_Z", 16]]],
            ["eval_python", "os.system('id')"],
        ],
    )
    assert ext["status"] == "COMPLETE"
    assert ext["llm_seeds_accepted"] == 1
    assert len(ext["llm_seeds_rejected"]) == 1


@pytest.mark.asyncio(loop_scope="session")
async def test_microstructure_persistence_and_market_quality_endpoints(client, auth_headers) -> None:
    factory = get_sessionmaker()
    now = dt.datetime.now(dt.UTC)
    now_ms = int(now.timestamp() * 1000)

    async with factory() as db:
        c_rows = [
            MarketCandle(
                symbol="BTCUSDT",
                interval="15m",
                open_time=now - dt.timedelta(minutes=15 * (40 - i)),
                close_time=now - dt.timedelta(minutes=15 * (39 - i)) - dt.timedelta(milliseconds=1),
                open=D("50000"),
                high=D("50100"),
                low=D("49900"),
                close=D("50050"),
                volume=D("120"),
                quote_volume=D("6006000"),
                is_final=True,
                source="binance",
            )
            for i in range(39)
        ]
        db.add_all(c_rows)
        db.add(
            MarketSnapshot(
                symbol="BTCUSDT",
                captured_at=now,
                last_price=D("50050"),
                mark_price=D("50052"),
                index_price=D("50048"),
                source_ts=now,
            )
        )
        assert await ingest_orderbook_payload(
            db,
            "BTCUSDT",
            {"bids": [["50049", "2.5"], ["50048", "1.5"]], "asks": [["50051", "1.0"], ["50052", "1.0"]]},
            now,
        ) == 1
        assert await ingest_agg_trades_payload(
            db,
            "BTCUSDT",
            [
                {"a": 1001, "p": "50050", "q": "0.5", "T": now_ms - 2000, "m": False},
                {"a": 1002, "p": "50049", "q": "0.2", "T": now_ms - 1000, "m": True},
            ],
            now,
        ) == 2
        assert await ingest_liquidations_payload(
            db,
            "BTCUSDT",
            [{"S": "SELL", "ap": "49800", "q": "0.4", "T": now_ms - 3000}],
            now,
        ) == 1
        assert await ingest_long_short_payload(
            db,
            "BTCUSDT",
            "15m",
            [{"timestamp": now_ms - 60000, "longShortRatio": "1.25", "longAccount": "0.555", "shortAccount": "0.445"}],
            [{"timestamp": now_ms - 60000, "buySellRatio": "1.12"}],
        ) == 1
        await db.commit()

    micro_resp = await client.get("/api/v1/market/microstructure/BTCUSDT", headers=auth_headers)
    assert micro_resp.status_code == 200, micro_resp.text
    m_body = micro_resp.json()
    assert len(m_body["orderbook_snapshots"]) == 1
    assert D(m_body["orderbook_snapshots"][0]["imbalance_ratio"]) > 0
    assert m_body["agg_trades_summary"]["sample_count"] == 2
    assert m_body["agg_trades_summary"]["net_flow_imbalance"] > 0
    assert len(m_body["liquidations"]) == 1
    assert len(m_body["long_short_ratios"]) == 1

    qual_resp = await client.get("/api/v1/market/quality/BTCUSDT?interval=15m", headers=auth_headers)
    assert qual_resp.status_code == 200, qual_resp.text
    q_body = qual_resp.json()
    assert q_body["research_eligible"] is True
    assert q_body["grade"] == "A"

    qd_resp = await client.get("/api/v1/factors/qd-archive?symbol=BTCUSDT", headers=auth_headers)
    assert qd_resp.status_code == 200, qd_resp.text
    assert qd_resp.json()["occupied_niches"] == 0
