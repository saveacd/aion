"""Immutable, point-in-time OHLCV inputs for research runs."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
from decimal import Decimal

from aion.quant.candles import Candle, detect_gaps, validate_candles

POINT_IN_TIME_FEATURES = frozenset({
    "orderbook_imbalance", "taker_flow_imbalance", "taker_flow_observed", "long_short_ratio", "liquidation_imbalance",
    "funding_rate", "open_interest", "peer_close", "peer_symbol", "point_in_time_schema",
})

INTERVAL_SECONDS = {
    "1m": 60, "3m": 180, "5m": 300, "15m": 900, "30m": 1800, "1h": 3600,
    "2h": 7200, "4h": 14400, "6h": 21600, "8h": 28800, "12h": 43200,
    "1d": 86400, "3d": 259200, "1w": 604800,
}


def freeze_candles(
    rows,
    *,
    symbol: str,
    interval: str,
    as_of: dt.datetime,
    funding=(),
    microstructure_by_bar: dict[str, dict[str, str]] | None = None,
) -> dict:
    bars = []
    for row in rows:
        if not (row.is_final and row.close_time <= as_of):
            continue
        t_iso = row.open_time.astimezone(dt.UTC).isoformat()
        entry = {
            "t": t_iso,
            "end": row.close_time.astimezone(dt.UTC).isoformat(),
            "source": row.source,
            **{
                key: str(getattr(row, field))
                for key, field in (
                    ("o", "open"),
                    ("h", "high"),
                    ("l", "low"),
                    ("c", "close"),
                    ("v", "volume"),
                )
            },
        }
        if microstructure_by_bar and t_iso in microstructure_by_bar:
            entry.update(microstructure_by_bar[t_iso])
        bars.append(entry)
    period = INTERVAL_SECONDS.get(interval)
    manifest = {"schema_version": 1, "symbol": symbol, "interval": interval,
                "as_of": as_of.astimezone(dt.UTC).isoformat(), "bars": bars,
                "funding": [
                    {"t": row.settled_at.astimezone(dt.UTC).isoformat(), "rate": str(row.rate)}
                    for row in funding if row.settled_at <= as_of
                ]}
    digest = hashlib.sha256(json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    if not period:
        return {**manifest, "dataset_id": digest, "quality": {"eligible": False, "issues": ["unknown_interval"]}}
    invalid = [
        {"code": "NON_FINITE_OHLCV", "index": index}
        for index, row in enumerate(bars)
        if any(not Decimal(row[key]).is_finite() for key in ("o", "h", "l", "c", "v"))
    ]
    if invalid:
        return {**manifest, "dataset_id": digest, "quality": {"eligible": False, "issues": invalid}}
    candles = restore_candles(manifest)
    issues = [
        {"code": issue.code.value, "index": issue.index, "message": issue.message}
        for issue in validate_candles(candles)
    ]
    for i, (older, newer) in enumerate(zip(candles, candles[1:], strict=False), start=1):
        seconds = (newer.open_time - older.open_time).total_seconds()
        if seconds % period != 0:
            issues.append({"code": "IRREGULAR_OPEN_TIMESTAMP", "index": i})
    gaps = detect_gaps(candles, period) if not issues else []
    for i, (row, candle) in enumerate(zip(bars, candles, strict=True)):
        observed = dt.datetime.fromisoformat(row["end"])
        if not dt.timedelta(0) <= candle.close_time - observed <= dt.timedelta(milliseconds=1):
            issues.append({"code": "CLOSE_TIMESTAMP_MISMATCH", "index": i})
    from aion.quant.data_quality import build_data_quality_scorecard

    scorecard = build_data_quality_scorecard(
        candles,
        interval_seconds=period,
        as_of=as_of,
        exchange_time=None,
        max_staleness_seconds=float(period * 4),
    )
    quality = {
        "eligible": bool(candles) and not issues and not gaps and scorecard["grade"] != "BLOCKED",
        "issues": issues,
        "gaps": [{"start": gap.start.isoformat(), "end": gap.end.isoformat(), "missing": gap.missing} for gap in gaps],
        "samples": len(candles),
        "scorecard": scorecard,
    }
    return {**manifest, "dataset_id": digest, "quality": quality}


def restore_candles(dataset: dict) -> list[Candle]:
    """Restore the precise OHLCV rows stored with the experiment."""
    period = INTERVAL_SECONDS[dataset["interval"]]
    return [
        Candle(
            dt.datetime.fromisoformat(row["t"]),
            *(Decimal(row[key]) for key in ("o", "h", "l", "c", "v")),
            period,
            features={key: value for key, value in row.items() if key in POINT_IN_TIME_FEATURES},
        )
        for row in dataset["bars"]
    ]
