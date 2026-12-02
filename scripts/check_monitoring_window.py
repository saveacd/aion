"""Check seven days of raw AION scrape samples for one Prometheus target."""

from __future__ import annotations

import argparse
import json
import math
import time
from itertools import pairwise
from urllib.parse import urlencode
from urllib.request import urlopen

WINDOW = 7 * 86400
METRICS = ("up", "aion_business_metrics_up")


def assess(series: list[dict], end: float, cadence: int) -> dict:
    """Report missing history, discontinuities and unsuccessful scrapes separately."""
    start = end - WINDOW
    details = {}
    for name in METRICS:
        matches = [s["values"] for s in series if s["metric"]["__name__"] == name]
        if len(matches) != 1:
            details[name] = {"series_count": len(matches), "complete": False}
            continue
        values = sorted(
            (float(t), float(v)) for t, v in matches[0] if start < float(t) <= end
        )
        times = [start, *(t for t, _ in values), end]
        max_gap = max(b - a for a, b in pairwise(times))
        bad = sum(v != 1 for _, v in values)
        details[name] = {
            "samples": len(values),
            "first_sample": values[0][0] if values else None,
            "last_sample": values[-1][0] if values else None,
            "longest_gap_seconds": round(max_gap, 3),
            "unsuccessful_samples": bad,
            # One second allows scrape-scheduler jitter at the expected cadence.
            "complete": len(values) >= math.floor(WINDOW / cadence) - 1
            and max_gap <= cadence + 1,
        }
    complete = all(d["complete"] for d in details.values())
    status = "INCOMPLETE_HISTORY"
    if complete:
        status = (
            "OUTAGES_OBSERVED"
            if any(d["unsuccessful_samples"] for d in details.values())
            else "CONTINUOUS"
        )
    return {
        "status": status,
        "window_start": start,
        "window_end": end,
        "scrape_seconds": cadence,
        "metrics": details,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prometheus", default="http://127.0.0.1:9090")
    parser.add_argument("--instance", default="backend:8000")
    parser.add_argument("--scrape-seconds", type=int, default=15)
    args = parser.parse_args()
    if not 1 <= args.scrape_seconds <= 300:
        parser.error("scrape interval must be between 1 and 300 seconds")
    # Allow one scrape interval for the last sample to finish being ingested.
    end = int(time.time()) - args.scrape_seconds
    query = (
        '{__name__=~"up|aion_business_metrics_up",job="aion",instance='
        + json.dumps(args.instance)
        + "}[7d]"
    )
    url = (
        args.prometheus.rstrip("/")
        + "/api/v1/query?"
        + urlencode({"query": query, "time": end})
    )
    with urlopen(url, timeout=60) as response:
        payload = json.load(response)
    if payload["status"] != "success" or payload["data"]["resultType"] != "matrix":
        raise RuntimeError("Prometheus did not return raw range samples")
    report = assess(payload["data"]["result"], end, args.scrape_seconds)
    report["instance"] = args.instance
    print(json.dumps(report, indent=2, sort_keys=True))
    return int(report["status"] != "CONTINUOUS")


if __name__ == "__main__":
    raise SystemExit(main())
