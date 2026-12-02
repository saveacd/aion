from __future__ import annotations

import datetime as dt
from decimal import Decimal

import pytest

from aion.exchange import (
    BinanceSpotVenueAdapter,
    BinanceUsdmVenueAdapter,
    MarketKind,
    MarketRiskIsolationRegistry,
    StrategyBudgetRequest,
    SymbolRules,
    allocate_multi_strategy_budgets,
)
from aion.services.observability import (
    build_release_and_incident_runbook,
    collect_host_resource_metrics,
    evaluate_production_alerts,
    format_prometheus_exposition,
)

D = Decimal


def test_prometheus_formatting_and_host_metrics() -> None:
    host = collect_host_resource_metrics()
    assert host["memory_rss_bytes"] > 0
    assert 0.0 <= host["disk_used_ratio"] <= 1.0

    text = format_prometheus_exposition({
        "orders_total": 12,
        "order_rejection_rate": 0.125,
        "market_staleness_by_symbol": {'BTC"USDT': 5.0},
        **host,
    })
    assert "aion_up 1" in text
    assert "aion_business_metrics_up 1" in text
    assert "# TYPE aion_orders_total gauge" in text
    assert "aion_orders_total 12" in text
    assert "aion_order_rejection_rate 0.125" in text
    assert r'aion_market_snapshot_age_seconds{symbol="BTC\"USDT"} 5.0' in text


def test_production_alert_rules_cover_all_critical_and_warn_slos() -> None:
    healthy = {
        "live_positions_unprotected": 0,
        "reconciliation_blocking_runs": 0,
        "orders_unknown_open": 0,
        "market_staleness_seconds": 12.0,
        "orders_total": 25,
        "order_rejection_rate": 0.04,
        "order_slippage_bps_mean": 2.5,
        "model_cost_usd_total": 3.2,
        "disk_used_ratio": 0.45,
    }
    assert evaluate_production_alerts(healthy) == []

    degraded = {
        "live_positions_unprotected": 1,
        "reconciliation_blocking_runs": 1,
        "orders_unknown_open": 2,
        "market_staleness_seconds": 360.0,
        "orders_total": 20,
        "order_rejection_rate": 0.35,
        "order_slippage_bps_mean": 22.0,
        "model_cost_usd_total": 30.0,
        "disk_used_ratio": 0.95,
    }
    alerts = evaluate_production_alerts(degraded)
    codes = {a["code"] for a in alerts}
    assert codes == {
        "UNPROTECTED_LIVE_POSITION",
        "RECONCILIATION_BLOCKING_ACTIVE",
        "UNKNOWN_ORDER_STATE_PENDING",
        "STALE_MARKET_FEED",
        "HIGH_ORDER_REJECTION_RATE",
        "EXCESSIVE_SLIPPAGE",
        "MODEL_COST_THRESHOLD_EXCEEDED",
        "LOW_DISK_HEADROOM",
    }

    runbook = build_release_and_incident_runbook(mainnet_unlocked=False, current_version="3.0.0")
    assert runbook["mainnet_unlocked"] is False
    assert len(runbook["canary_stages"]) == 3
    assert len(runbook["human_takeover_steps"]) >= 5


def test_venue_adapters_and_market_isolation_prevent_spillover() -> None:
    usdm = BinanceUsdmVenueAdapter()
    spot = BinanceSpotVenueAdapter()
    assert usdm.capabilities.market_kind == MarketKind.CRYPTO_USDM_PERP
    assert usdm.capabilities.supports_short is True
    assert usdm.capabilities.supports_algo_protection is True
    assert spot.capabilities.market_kind == MarketKind.CRYPTO_SPOT
    assert spot.capabilities.supports_short is False
    assert spot.capabilities.supports_leverage is False

    rules = SymbolRules(
        symbol="BTCUSDT",
        tick_size=D("0.10"),
        step_size=D("0.001"),
        min_qty=D("0.001"),
        min_notional=D("5"),
        price_precision=1,
        quantity_precision=3,
    )
    qty, px = usdm.quantize_order(rules, quantity=D("0.0129"), price=D("65432.18"))
    assert qty == D("0.012")
    assert px == D("65432.10")
    assert usdm.normalize_symbol("btc/usdt") == "BTCUSDT"

    registry = MarketRiskIsolationRegistry(error_threshold=2)
    registry.record_venue_error("binance_spot", "EXCHANGE_MAINTENANCE")
    assert registry.can_open_new_risk("binance_spot")[0] is True
    registry.record_venue_error("binance_spot", "EXCHANGE_MAINTENANCE")
    spot_ok, spot_reason = registry.can_open_new_risk("binance_spot")
    assert spot_ok is False
    assert spot_reason == "VENUE_ISOLATED:EXCHANGE_MAINTENANCE"
    # Healthy venue must NOT be affected by isolated secondary venue!
    assert registry.can_open_new_risk("binance_usdm") == (True, None)


def test_multi_strategy_budget_allocator_strict_conservation() -> None:
    registry = MarketRiskIsolationRegistry(error_threshold=1)
    registry.record_venue_error("binance_spot", "FEED_STALE")

    requests = [
        StrategyBudgetRequest(
            strategy_id="strat_trend_btc",
            venue_id="binance_usdm",
            symbol="BTCUSDT",
            priority_score=2.0,
            requested_exposure_usd=D("2500"),
        ),
        StrategyBudgetRequest(
            strategy_id="strat_mr_eth",
            venue_id="binance_usdm",
            symbol="ETHUSDT",
            priority_score=1.0,
            requested_exposure_usd=D("2000"),
        ),
        StrategyBudgetRequest(
            strategy_id="strat_spot_sol",
            venue_id="binance_spot",
            symbol="SOLUSDT",
            priority_score=3.0,
            requested_exposure_usd=D("1500"),
        ),
    ]
    res = allocate_multi_strategy_budgets(
        requests,
        account_max_exposure_usd=D("3000"),
        account_daily_loss_limit_usd=D("120"),
        venue_registry=registry,
        existing_reserved_exposure_usd=D("600"),
    )
    assert "strat_spot_sol" in res["blocked"]
    assert res["blocked"]["strat_spot_sol"].startswith("VENUE_ISOLATED")
    total_exp = D(res["total_allocated_exposure_usd"])
    total_loss = D(res["total_allocated_daily_loss_usd"])
    # Strict conservation: allocated + existing_reserved <= account_max_exposure_usd
    assert total_exp + D("600") <= D("3000")
    assert total_loss <= D("120")
    assert D(res["allocations"]["strat_trend_btc"]["granted_exposure_usd"]) > D(
        res["allocations"]["strat_mr_eth"]["granted_exposure_usd"]
    )


@pytest.mark.asyncio(loop_scope="session")
async def test_metrics_and_system_v220_v221_endpoints(client, auth_headers, monkeypatch) -> None:
    # /metrics must remain 404 without valid token
    r_disabled = await client.get("/metrics")
    assert r_disabled.status_code == 404

    monkeypatch.setenv("AION_METRICS_TOKEN", "secret-prom-token")
    r_wrong = await client.get("/metrics", headers={"X-Metrics-Token": "wrong"})
    assert r_wrong.status_code == 404
    r_wrong_bearer = await client.get("/metrics", headers={"Authorization": "Bearer wrong"})
    assert r_wrong_bearer.status_code == 404

    r_ok = await client.get("/metrics", headers={"X-Metrics-Token": "secret-prom-token"})
    assert r_ok.status_code == 200
    assert "aion_up 1" in r_ok.text
    assert "aion_order_rejection_rate" in r_ok.text
    assert "aion_order_slippage_bps_mean" in r_ok.text
    assert "aion_live_positions_unprotected" in r_ok.text

    r_bearer = await client.get("/metrics", headers={"Authorization": "Bearer secret-prom-token"})
    assert r_bearer.status_code == 200
    assert "version=0.0.4" in r_bearer.headers["content-type"]
    assert "aion_business_metrics_up 1" in r_bearer.text
    assert 'aion_production_alert_active{code="STALE_MARKET_FEED",severity="CRITICAL"} 1' in r_bearer.text

    obs = await client.get("/api/v1/system/observability", headers=auth_headers)
    assert obs.status_code == 200
    obs_body = obs.json()
    assert obs_body["status"] in ("ok", "warn", "critical")
    assert "order_slippage_bps_mean" in obs_body["metrics"]
    assert "human_takeover_steps" in obs_body["runbook"]

    venues = await client.get("/api/v1/system/venues", headers=auth_headers)
    assert venues.status_code == 200
    venue_ids = {v["venue_id"] for v in venues.json()["venues"]}
    assert {"binance_usdm", "binance_spot"} <= venue_ids

    iso = await client.post(
        "/api/v1/system/venues/isolate",
        json={"venue_id": "binance_spot", "isolate": True, "reason": "DRILL_ISOLATION"},
        headers=auth_headers,
    )
    assert iso.status_code == 200
    assert iso.json()["isolated"] is True

    alloc = await client.post(
        "/api/v1/system/venues/allocate-budgets",
        json={
            "account_max_exposure_usd": 3000.0,
            "account_daily_loss_limit_usd": 90.0,
            "existing_reserved_exposure_usd": 500.0,
            "requests": [
                {
                    "strategy_id": "alpha_btc",
                    "venue_id": "binance_usdm",
                    "symbol": "BTCUSDT",
                    "priority_score": 2.0,
                    "requested_exposure_usd": 2000.0,
                },
                {
                    "strategy_id": "spot_blocked",
                    "venue_id": "binance_spot",
                    "symbol": "BTCUSDT",
                    "priority_score": 1.0,
                    "requested_exposure_usd": 1000.0,
                },
            ],
        },
        headers=auth_headers,
    )
    assert alloc.status_code == 200
    alloc_body = alloc.json()
    assert "alpha_btc" in alloc_body["allocations"]
    assert "spot_blocked" in alloc_body["blocked"]

    # Restore venue state after test
    restore = await client.post(
        "/api/v1/system/venues/isolate",
        json={"venue_id": "binance_spot", "isolate": False, "reason": "DRILL_DONE"},
        headers=auth_headers,
    )
    assert restore.status_code == 200
    assert restore.json()["isolated"] is False


@pytest.mark.asyncio(loop_scope="session")
async def test_budget_api_conserves_daily_loss_across_concurrent_first_reservations(client, auth_headers):
    import asyncio
    from decimal import Decimal

    async def reserve(strategy):
        return await client.post(
            "/api/v1/system/venues/allocate-budgets",
            json={
                "account_max_exposure_usd": 100,
                "account_daily_loss_limit_usd": 10,
                "requests": [{"strategy_id": strategy, "requested_exposure_usd": 60}],
            },
            headers=auth_headers,
        )

    responses = await asyncio.gather(reserve("first"), reserve("second"))
    assert all(response.status_code == 200 for response in responses)
    assert sum(Decimal(response.json()["total_allocated_daily_loss_usd"]) for response in responses) == 10
    assert sum(Decimal(response.json()["total_allocated_exposure_usd"]) for response in responses) <= 100


@pytest.mark.asyncio(loop_scope="session")
async def test_monitoring_counts_only_complete_aligned_candles(db_session, settings):
    from aion.models.market import MarketCandle, MarketSnapshot
    from aion.services.observability import production_observability

    now = dt.datetime.now(dt.UTC)
    # The middle of the observed window also works across a quarter-hour boundary.
    opened = dt.datetime.fromtimestamp(int(now.timestamp()) // 900 * 900 - 12 * 3600, dt.UTC)
    for offset, final in ((0, True), (1, True), (900, False), (-2 * 86400, True)):
        start = opened + dt.timedelta(seconds=offset)
        db_session.add(MarketCandle(
            symbol="BTCUSDT", interval="15m", open_time=start,
            close_time=start + dt.timedelta(minutes=15), is_final=final,
            open=1, high=1, low=1, close=1, volume=1, quote_volume=1,
        ))
    db_session.add(MarketSnapshot(symbol="BTCUSDT", captured_at=now, last_price=1))
    await db_session.flush()
    metrics, alerts = await production_observability(db_session, settings)
    gaps = metrics["market_candle_gap_ratio_24h_by_symbol"]
    assert gaps["BTCUSDT"] == pytest.approx(95 / 96)
    assert gaps["ETHUSDT"] == 1
    feed = next(alert for alert in alerts if alert["code"] == "STALE_MARKET_FEED")
    assert "ETHUSDT" in feed["missing_symbols"]
    assert "BTCUSDT" not in feed["missing_symbols"]


@pytest.mark.asyncio(loop_scope="session")
async def test_metrics_collection_outage_then_recovery(client, monkeypatch):
    async def unavailable(*args):
        raise RuntimeError("internal diagnostic detail")

    monkeypatch.setenv("AION_METRICS_TOKEN", "drill-token")
    headers = {"Authorization": "Bearer drill-token"}
    with monkeypatch.context() as patch:
        patch.setattr("aion.services.observability.production_observability", unavailable)
        outage = await client.get("/metrics", headers=headers)
    assert outage.status_code == 200
    assert "aion_up 1" in outage.text
    assert "aion_business_metrics_up 0" in outage.text
    assert "internal diagnostic detail" not in outage.text
    assert "aion_orders_total" not in outage.text
    restored = await client.get("/metrics", headers=headers)
    assert "aion_business_metrics_up 1" in restored.text
