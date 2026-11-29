"""Unified market data quality scorecard and clock-skew monitor (PHASE 02 — v2.15-B).

Evaluates OHLCV continuity, duplicate/out-of-order timestamps, price/volume
outliers, exchange-vs-local clock skew, feed staleness, and microstructure /
derivatives archive coverage. Data anomalies explicitly block research and/or
live trading rather than silently polluting downstream calculations.
"""

from __future__ import annotations

import datetime as dt
import math
import statistics
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any


@dataclass(frozen=True, slots=True)
class ClockSkewStatus:
    skew_ms: float
    severity: str  # OK | WARN | CRITICAL
    within_tolerance: bool
    message: str


def evaluate_clock_skew(
    exchange_time: dt.datetime | None,
    local_time: dt.datetime | None = None,
    *,
    warn_ms: float = 2_000.0,
    critical_ms: float = 30_000.0,
) -> ClockSkewStatus:
    """Assess clock drift between exchange server timestamp and local UTC clock."""
    now = local_time or dt.datetime.now(dt.UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=dt.UTC)
    if exchange_time is None:
        return ClockSkewStatus(
            skew_ms=float("inf"),
            severity="CRITICAL",
            within_tolerance=False,
            message="Exchange timestamp missing; clock synchronization unverified.",
        )
    ex_ts = exchange_time if exchange_time.tzinfo is not None else exchange_time.replace(tzinfo=dt.UTC)
    skew_ms = abs((ex_ts - now).total_seconds() * 1000.0)
    if skew_ms >= critical_ms:
        return ClockSkewStatus(
            skew_ms=round(skew_ms, 2),
            severity="CRITICAL",
            within_tolerance=False,
            message=f"Clock skew {skew_ms:.0f}ms exceeds critical threshold {critical_ms:.0f}ms.",
        )
    if skew_ms >= warn_ms:
        return ClockSkewStatus(
            skew_ms=round(skew_ms, 2),
            severity="WARN",
            within_tolerance=True,
            message=f"Elevated clock skew {skew_ms:.0f}ms (warn threshold {warn_ms:.0f}ms).",
        )
    return ClockSkewStatus(
        skew_ms=round(skew_ms, 2),
        severity="OK",
        within_tolerance=True,
        message="Clock skew within normal operating bounds.",
    )


def build_data_quality_scorecard(
    candles: Sequence[Any],
    *,
    interval_seconds: int,
    as_of: dt.datetime | None = None,
    exchange_time: dt.datetime | None = None,
    snapshot_captured_at: dt.datetime | None = None,
    require_exchange_time: bool = False,
    max_staleness_seconds: float = 180.0,
    outlier_return_threshold: float = 0.35,
    microstructure_counts: Mapping[str, int] | None = None,
) -> dict[str, Any]:
    """Compute a 0–100 deterministic data quality scorecard and alert list.

    Separates exchange-vs-local clock skew (``exchange_time`` vs ``snapshot_captured_at``)
    from feed latency / snapshot staleness (``now`` vs ``snapshot_captured_at``), and
    never synthesizes zero clock skew when ``exchange_time`` is missing (A12).
    """
    now = as_of or dt.datetime.now(dt.UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=dt.UTC)

    cap_ts = snapshot_captured_at
    if cap_ts is not None and cap_ts.tzinfo is None:
        cap_ts = cap_ts.replace(tzinfo=dt.UTC)

    alerts: list[dict[str, Any]] = []
    if exchange_time is None:
        clock = ClockSkewStatus(
            skew_ms=float("nan"),
            severity="CRITICAL" if require_exchange_time else "UNVERIFIED",
            within_tolerance=not require_exchange_time,
            message="Exchange timestamp missing; clock skew unverified.",
        )
        alerts.append({
            "code": "EXCHANGE_TIME_MISSING",
            "severity": "CRITICAL" if require_exchange_time else "WARN",
            "message": clock.message,
            "skew_ms": None,
        })
    else:
        # Compare exchange_time against the local clock when that snapshot was captured,
        # so an old snapshot is classified as feed staleness rather than clock drift (A12).
        clock_ref = cap_ts or now
        clock = evaluate_clock_skew(exchange_time, clock_ref)
        if clock.severity != "OK":
            alerts.append({
                "code": "CLOCK_SKEW_CRITICAL" if not clock.within_tolerance else "CLOCK_SKEW_WARN",
                "severity": clock.severity,
                "message": clock.message,
                "skew_ms": clock.skew_ms if math.isfinite(clock.skew_ms) else None,
            })

    snapshot_staleness_seconds: float | None = (
        max(0.0, (now - cap_ts).total_seconds()) if cap_ts is not None else None
    )

    n = len(candles)
    if n == 0:
        alerts.append({"code": "EMPTY_CANDLE_SERIES", "severity": "CRITICAL", "message": "No finalized candles available."})
        return {
            "score": 0.0,
            "grade": "BLOCKED",
            "research_eligible": False,
            "trading_eligible": False,
            "sample_count": 0,
            "clock_skew": {
                "skew_ms": clock.skew_ms if math.isfinite(clock.skew_ms) else None,
                "severity": clock.severity,
                "within_tolerance": clock.within_tolerance,
            },
            "anomalies": {
                "duplicates": 0,
                "out_of_order": 0,
                "missing_bars": 0,
                "invalid_ohlcv": 0,
                "extreme_outliers": 0,
            },
            "staleness_seconds": None,
            "microstructure_coverage": dict(microstructure_counts or {}),
            "alerts": alerts,
        }

    def _open_time(row: Any) -> dt.datetime:
        val = getattr(row, "open_time", None)
        if val is None and isinstance(row, Mapping):
            raw = row.get("open_time") or row.get("t")
            val = dt.datetime.fromisoformat(str(raw)) if not isinstance(raw, dt.datetime) else raw
        if not isinstance(val, dt.datetime):
            raise TypeError("candle open_time must be a datetime")
        return val if val.tzinfo is not None else val.replace(tzinfo=dt.UTC)

    def _num(row: Any, attr: str, short: str) -> float:
        raw = row.get(attr, row.get(short, 0)) if isinstance(row, Mapping) else getattr(row, attr, 0)
        return float(Decimal(str(raw)))

    duplicates = 0
    out_of_order = 0
    missing_bars = 0
    invalid_ohlcv = 0
    extreme_outliers = 0

    prev_ts: dt.datetime | None = None
    prev_close: float | None = None
    returns_abs: list[float] = []

    for row in candles:
        ts = _open_time(row)
        o = _num(row, "open", "o")
        h = _num(row, "high", "h")
        low = _num(row, "low", "l")
        c = _num(row, "close", "c")
        v = _num(row, "volume", "v")

        if (
            not all(math.isfinite(x) for x in (o, h, low, c, v))
            or low <= 0
            or h < max(o, c)
            or low > min(o, c)
            or v < 0
        ):
            invalid_ohlcv += 1

        if prev_ts is not None:
            delta = (ts - prev_ts).total_seconds()
            if delta == 0:
                duplicates += 1
            elif delta < 0:
                out_of_order += 1
            elif interval_seconds > 0 and delta > interval_seconds * 1.01:
                missing_bars += max(1, int(round(delta / interval_seconds)) - 1)

        if prev_close is not None and prev_close > 0 and c > 0:
            ret = abs(c / prev_close - 1.0)
            returns_abs.append(ret)
            if ret >= outlier_return_threshold:
                extreme_outliers += 1
        prev_ts = ts
        prev_close = c

    last_open = _open_time(candles[-1])
    last_close = last_open + dt.timedelta(seconds=max(1, interval_seconds))
    candle_staleness_seconds = max(0.0, (now - last_close).total_seconds())
    staleness_seconds = (
        max(candle_staleness_seconds, snapshot_staleness_seconds)
        if snapshot_staleness_seconds is not None
        else candle_staleness_seconds
    )
    stale_feed = staleness_seconds > max_staleness_seconds

    if duplicates:
        alerts.append({"code": "DUPLICATE_TIMESTAMPS", "severity": "CRITICAL", "count": duplicates})
    if out_of_order:
        alerts.append({"code": "OUT_OF_ORDER_TIMESTAMPS", "severity": "CRITICAL", "count": out_of_order})
    if invalid_ohlcv:
        alerts.append({"code": "INVALID_OHLCV_BARS", "severity": "CRITICAL", "count": invalid_ohlcv})
    if missing_bars:
        alerts.append({
            "code": "DATA_GAPS_DETECTED",
            "severity": "CRITICAL" if missing_bars > 2 else "WARN",
            "missing_bars": missing_bars,
        })
    if extreme_outliers:
        alerts.append({"code": "EXTREME_RETURN_OUTLIERS", "severity": "WARN", "count": extreme_outliers})
    if stale_feed:
        alerts.append({
            "code": "STALE_MARKET_FEED",
            "severity": "WARN",
            "staleness_seconds": round(staleness_seconds, 2),
            "snapshot_staleness_seconds": round(snapshot_staleness_seconds, 2) if snapshot_staleness_seconds is not None else None,
        })

    micro = dict(microstructure_counts or {})
    micro_bonus = 0.0
    if micro:
        present_streams = sum(1 for key in ("orderbook_snapshots", "agg_trades", "liquidations", "long_short_ratios") if micro.get(key, 0) > 0)
        micro_bonus = present_streams * 2.5  # up to +10 points when full microstructure depth is archived

    score = 90.0 + micro_bonus
    if not clock.within_tolerance:
        score -= 45.0
    elif clock.severity == "WARN":
        score -= 10.0
    score -= duplicates * 25.0
    score -= out_of_order * 25.0
    score -= invalid_ohlcv * 30.0
    score -= min(40.0, missing_bars * 8.0)
    score -= min(20.0, extreme_outliers * 5.0)
    if stale_feed:
        score -= 15.0
    score = round(max(0.0, min(100.0, score)), 2)

    hard_integrity_ok = (
        clock.within_tolerance
        and duplicates == 0
        and out_of_order == 0
        and invalid_ohlcv == 0
    )
    research_eligible = hard_integrity_ok and missing_bars == 0 and n >= 30
    trading_eligible = hard_integrity_ok and not stale_feed and score >= 70.0

    if not hard_integrity_ok or score < 50.0:
        grade = "BLOCKED"
    elif score >= 85.0:
        grade = "A"
    elif score >= 70.0:
        grade = "B"
    else:
        grade = "C"

    return {
        "score": score,
        "grade": grade,
        "research_eligible": research_eligible,
        "trading_eligible": trading_eligible,
        "sample_count": n,
        "median_abs_return": round(statistics.median(returns_abs), 6) if returns_abs else 0.0,
        "staleness_seconds": round(staleness_seconds, 2),
        "snapshot_staleness_seconds": (
            round(snapshot_staleness_seconds, 2) if snapshot_staleness_seconds is not None else None
        ),
        "clock_skew": {
            "skew_ms": clock.skew_ms if math.isfinite(clock.skew_ms) else None,
            "severity": clock.severity,
            "within_tolerance": clock.within_tolerance,
        },
        "anomalies": {
            "duplicates": duplicates,
            "out_of_order": out_of_order,
            "missing_bars": missing_bars,
            "invalid_ohlcv": invalid_ohlcv,
            "extreme_outliers": extreme_outliers,
        },
        "microstructure_coverage": micro,
        "alerts": alerts,
    }
