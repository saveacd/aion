"""Regression tests for Batch 2-B audit defects A12-A14 on v2.16.1-dev."""

from __future__ import annotations

import datetime as dt
import uuid
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from aion.quant.data_quality import build_data_quality_scorecard
from aion.quant.datasets import freeze_candles
from aion.services.discovery_library import _maybe_archive_qd_elite


def _make_candles(count: int = 35, *, end_age_seconds: int = 10) -> tuple[list[SimpleNamespace], dt.datetime]:
    now = dt.datetime(2026, 6, 1, 12, 0, 0, tzinfo=dt.UTC)
    last_close = now - dt.timedelta(seconds=end_age_seconds)
    rows: list[SimpleNamespace] = []
    for i in range(count):
        close_t = last_close - dt.timedelta(hours=(count - 1 - i))
        open_t = close_t - dt.timedelta(hours=1)
        p = D("100") + D(str(i)) * D("0.1")
        rows.append(
            SimpleNamespace(
                open_time=open_t,
                close_time=close_t,
                open=p,
                high=p + D("0.5"),
                low=p - D("0.5"),
                close=p + D("0.1"),
                volume=D("500"),
                is_final=True,
                source="binance",
            )
        )
    return rows, now


# ---------------------------------------------------------------------------
# A12: Separate clock skew from snapshot staleness; never synthesize 0 skew
# when exchange_time is missing; wire scorecard into freeze_candles.
# ---------------------------------------------------------------------------


def test_a12_stale_snapshot_is_staleness_not_clock_skew() -> None:
    candles, now = _make_candles(35, end_age_seconds=10)
    # Snapshot captured 35s ago, exchange_time within 100ms of captured_at ->
    # MUST NOT be flagged as CRITICAL clock skew!
    captured = now - dt.timedelta(seconds=35)
    exchange_ts = captured - dt.timedelta(milliseconds=100)
    sc = build_data_quality_scorecard(
        candles,
        interval_seconds=3600,
        as_of=now,
        exchange_time=exchange_ts,
        snapshot_captured_at=captured,
        max_staleness_seconds=30.0,
    )
    assert sc["clock_skew"]["severity"] == "OK"
    assert sc["clock_skew"]["within_tolerance"] is True
    assert sc["clock_skew"]["skew_ms"] == pytest.approx(100.0, abs=1.0)
    assert sc["snapshot_staleness_seconds"] == pytest.approx(35.0, abs=0.5)
    assert any(a["code"] == "STALE_MARKET_FEED" for a in sc["alerts"])
    assert not any(a["code"] == "CLOCK_SKEW_CRITICAL" for a in sc["alerts"])


def test_a12_missing_exchange_time_is_unverified_not_zero_skew() -> None:
    candles, now = _make_candles(35, end_age_seconds=10)
    sc = build_data_quality_scorecard(
        candles,
        interval_seconds=3600,
        as_of=now,
        exchange_time=None,
    )
    assert sc["clock_skew"]["skew_ms"] is None
    assert sc["clock_skew"]["severity"] == "UNVERIFIED"
    assert any(a["code"] == "EXCHANGE_TIME_MISSING" for a in sc["alerts"])


def test_a12_freeze_candles_embeds_data_quality_scorecard() -> None:
    candles, now = _make_candles(35, end_age_seconds=10)
    ds = freeze_candles(candles, symbol="BTCUSDT", interval="1h", as_of=now)
    assert "scorecard" in ds["quality"]
    assert ds["quality"]["eligible"] is True
    assert ds["quality"]["scorecard"]["grade"] in {"A", "B"}


# ---------------------------------------------------------------------------
# A14: QD archive strictly rejects FAILED and AWAITING_REPLICATION factors
# and admits ACTIVE factors that passed independent validation.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a14_qd_archive_rejects_non_active_and_admits_active_passed() -> None:
    task = SimpleNamespace(id=uuid.uuid4(), user_id=uuid.uuid4(), symbol="BTCUSDT", interval="1h", horizon_bars=8)
    dataset = {"dataset_id": "ds-1", "bars": []}
    primary = {"rank_ic": 0.08, "net_return_per_interval": 0.002, "passed": True}

    added: list[object] = []

    class _FakeDb:
        async def scalar(self, stmt):
            return None

        def add(self, obj):
            added.append(obj)

    db = _FakeDb()

    for bad_status in ("FAILED", "AWAITING_REPLICATION", "DEGRADED", "CANDIDATE"):
        rec = SimpleNamespace(
            id=uuid.uuid4(),
            expression=["MOMENTUM", 8],
            status=bad_status,
        )
        ok = await _maybe_archive_qd_elite(
            db, task, rec, dataset, {}, primary, observation={"passed": True, "status": bad_status}
        )
        assert ok is False
    assert len(added) == 0

    active_rec = SimpleNamespace(
        id=uuid.uuid4(),
        expression=["MOMENTUM", 8],
        status="ACTIVE",
    )
    ok_fail_obs = await _maybe_archive_qd_elite(
        db, task, active_rec, dataset, {}, primary, observation={"passed": False, "status": "ACTIVE"}
    )
    assert ok_fail_obs is False
    assert len(added) == 0

    ok_pass = await _maybe_archive_qd_elite(
        db, task, active_rec, dataset, {}, primary, observation={"passed": True, "status": "ACTIVE"}
    )
    assert ok_pass is True
    assert len(added) == 1
