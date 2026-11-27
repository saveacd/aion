"""Routed market stream payloads, freshness and ordering."""

from __future__ import annotations

import datetime as dt
from decimal import Decimal

import pytest

from aion.models.base import utcnow
from aion.models.market import MarketSnapshot
from aion.services import market_stream


def test_depth_trade_and_liquidation_samples_reject_stale_or_replayed_frames(monkeypatch):
    monkeypatch.setattr(market_stream, "_EVENTS", {})
    monkeypatch.setattr(market_stream, "_PRICES", {})
    ms = int(dt.datetime.now(dt.UTC).timestamp() * 1000)
    process = market_stream.process_market_event
    process({"e": "aggTrade", "s": "BTCUSDT", "E": ms, "a": 2, "p": "100", "q": "2"})
    process({"e": "aggTrade", "s": "BTCUSDT", "E": ms, "a": 1, "p": "999", "q": "2"})
    process({"e": "aggTrade", "s": "BTCUSDT", "E": ms - 90_000, "a": 3, "p": "999", "q": "2"})
    process({"e": "depthUpdate", "s": "BTCUSDT", "E": ms, "u": 3,
             "b": [["99", "1"]], "a": [["101", "1"]]})
    process({"e": "forceOrder", "E": ms, "o": {"s": "BTCUSDT", "S": "SELL", "ap": "101", "z": "1"}})
    events = market_stream.recent_market_events("BTCUSDT")
    assert events["aggTrade"]["price"] == "100"
    assert events["depthUpdate"]["event_id"] == 3
    assert events["forceOrder"]["side"] == "SELL"


@pytest.mark.asyncio(loop_scope="session")
async def test_market_snapshot_prefers_newer_data_and_dates_spread(
    client, auth_headers, db_session, monkeypatch
):
    now = utcnow()
    stale = now - dt.timedelta(minutes=10)
    monkeypatch.setattr(market_stream, "_PRICES", {"BTCUSDT": {"price": Decimal(99), "ts": stale}})
    monkeypatch.setattr(market_stream, "_EVENTS", {})
    db_session.add_all([
        MarketSnapshot(symbol="BTCUSDT", captured_at=now, source_ts=now, last_price=101),
        MarketSnapshot(symbol="ETHUSDT", captured_at=now, source_ts=stale, last_price=50),
    ])
    await db_session.commit()
    market_stream.process_market_event({
        "e": "depthUpdate", "s": "BTCUSDT", "E": int(now.timestamp() * 1000), "u": 1,
        "b": [["99", "1"]], "a": [["101", "1"]],
    })
    response = await client.get("/api/v1/market/snapshot/BTCUSDT", headers=auth_headers)
    assert response.status_code == 200
    ticker = response.json()["ticker"]
    assert Decimal(ticker["last_price"]) == 101
    assert Decimal(ticker["spread_bps"]) == 200
    assert ticker["book_source_ts"]
    assert ticker["stale"] is False
    response = await client.get("/api/v1/market/snapshot/ETHUSDT", headers=auth_headers)
    assert response.json()["ticker"]["stale"] is True
    assert response.json()["ticker"]["spread_bps"] is None
