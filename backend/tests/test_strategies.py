from __future__ import annotations

import pytest

pytestmark = pytest.mark.asyncio(loop_scope="session")


async def _create_strategy(client, headers, name: str = "Momentum") -> dict:
    response = await client.post(
        "/api/v1/strategies",
        json={
            "name": name,
            "description": "test strategy",
            "symbols": ["BTCUSDT"],
            "interval": "15m",
        },
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return response.json()


async def test_create_and_list_strategies(client, auth_headers):
    created = await _create_strategy(client, auth_headers)
    assert created["state"] == "RESEARCH"
    assert created["symbols"] == ["BTCUSDT"]

    listing = await client.get("/api/v1/strategies", headers=auth_headers)
    assert listing.status_code == 200
    assert listing.json()["total"] == 1


async def test_duplicate_name_conflicts(client, auth_headers):
    await _create_strategy(client, auth_headers)
    response = await client.post(
        "/api/v1/strategies",
        json={"name": "Momentum", "symbols": ["ETHUSDT"], "interval": "15m"},
        headers=auth_headers,
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "CONFLICT"


async def test_version_creation_increments(client, auth_headers):
    strategy = await _create_strategy(client, auth_headers)
    for expected in (1, 2):
        response = await client.post(
            f"/api/v1/strategies/{strategy['id']}/versions",
            json={"params": {"fast": 12}, "change_note": f"v{expected}"},
            headers=auth_headers,
        )
        assert response.status_code == 201, response.text
        assert response.json()["version"] == expected


async def test_illegal_transition_is_conflict(client, auth_headers):
    strategy = await _create_strategy(client, auth_headers)
    response = await client.post(
        f"/api/v1/strategies/{strategy['id']}/state",
        json={"state": "ACTIVE"},
        headers=auth_headers,
    )
    assert response.status_code == 409
    assert "allowed" in response.json()["error"]["details"]


async def test_lifecycle_reaches_active_with_version(client, auth_headers, login, observed_research_candidate, db_session):
    from conftest import _create_user

    await _create_user("reviewer", "Aion-Reviewer-Passw0rd!", is_admin=True)
    reviewer = await login("reviewer", "Aion-Reviewer-Passw0rd!")
    policy = await client.put("/api/v1/risk/policy", headers=auth_headers, json={"max_leverage": 5})
    assert policy.status_code == 200, policy.text
    strategy = await _create_strategy(client, auth_headers)
    strategy_id = strategy["id"]
    candidate, observation = await observed_research_candidate()
    version = await client.post(
        f"/api/v1/strategies/{strategy_id}/versions",
        json={"research_candidate_id": str(candidate.id), "risk_assumptions": {
            "max_leverage": 2, "max_position_notional_usd": 500, "max_drawdown_pct": 5,
            "stop_loss_pct": 2, "paper_max_drawdown_pct": 3, "paper_observation_days": 14,
            "paper_trade_count": 30, "oos_passed": True, "paper_pnl_positive": True,
            "funding_costs_included": True, "slippage_costs_included": True,
        }},
        headers=auth_headers,
    )
    assert version.status_code == 201, version.text
    version_id = version.json()["id"]
    endpoint = f"/api/v1/strategies/{strategy_id}/state"
    for state in ("BACKTEST", "PAPER", "SHADOW"):
        response = await client.post(endpoint, json={"state": state}, headers=auth_headers)
        assert response.status_code == 200, response.text

    approval = {"state": "APPROVED", "version_id": version_id}
    assert (await client.post(endpoint, json=approval, headers=auth_headers)).status_code == 403
    manual = await client.post(f"/api/v1/strategies/{strategy_id}/versions", headers=auth_headers,
                               json={"params": {"fast": 9}, "risk_assumptions": version.json()["risk_assumptions"]})
    unverified = await client.post(endpoint, json={"state": "APPROVED", "version_id": manual.json()["id"]}, headers=reviewer)
    assert unverified.status_code == 409
    assert "VERSION_RESEARCH_EVIDENCE_MISSING" in unverified.json()["error"]["details"]["failures"]
    injected = await client.post(f"/api/v1/research-lab/paper/sessions/{observation.id}/trades", headers=auth_headers,
                                 json={"symbol": "BTCUSDT", "side": "LONG", "entry_price": 1, "quantity": 1})
    assert injected.status_code == 409
    from sqlalchemy import select

    from aion.models import AuditLog
    from aion.models.research import PaperTradeRecord

    trade = await db_session.scalar(select(PaperTradeRecord).where(PaperTradeRecord.session_id == observation.id).limit(1))
    trade.status = "OPEN"
    await db_session.commit()
    too_short = await client.post(endpoint, json=approval, headers=reviewer)
    assert too_short.status_code == 409
    assert "PAPER_SAMPLE_TOO_SMALL" in too_short.json()["error"]["details"]["failures"]
    trade.status = "CLOSED"
    edited = AuditLog(actor="historical_test_user", action="paper_trade.closed", target=str(trade.id))
    db_session.add(edited)
    await db_session.commit()
    contaminated = await client.post(endpoint, json=approval, headers=reviewer)
    assert contaminated.status_code == 409
    assert "MANUALLY_EDITED_PAPER_SESSION" in contaminated.json()["error"]["details"]["failures"]
    await db_session.delete(edited)
    from datetime import timedelta

    from aion.models.market import MarketFundingSettlement

    unpublished_charge = MarketFundingSettlement(symbol=trade.symbol, settled_at=trade.opened_at + timedelta(seconds=1), rate="0.001")
    db_session.add(unpublished_charge)
    await db_session.commit()
    missing_cost = await client.post(endpoint, json=approval, headers=reviewer)
    assert missing_cost.status_code == 409
    assert "REQUIRED_EVIDENCE_NOT_CONFIRMED_FUNDING_COSTS_INCLUDED" in missing_cost.json()["error"]["details"]["failures"]
    await db_session.delete(unpublished_charge)
    await db_session.commit()
    reviewed = await client.post(endpoint, json=approval, headers=reviewer)
    assert reviewed.status_code == 200, reviewed.text

    activated = await client.post(endpoint, json={"state": "ACTIVE", "version_id": version_id}, headers=auth_headers)
    assert activated.status_code == 200, activated.text
    assert activated.json()["state"] == "ACTIVE"
    assert activated.json()["active_version_id"] == version_id

    decay = await client.post(f"/api/v1/strategies/{strategy_id}/decay-check",
                              headers=auth_headers, json={"expected_version_id": version_id})
    assert decay.status_code == 200 and decay.json()["status"] != "PENDING_EVIDENCE", decay.text
    versions = await client.get(f"/api/v1/strategies/{strategy_id}/versions", headers=auth_headers)
    assert versions.status_code == 200
    assert next(v for v in versions.json() if v["id"] == version_id)["is_approved"] is True


async def test_backtests_empty_when_none_exist(client, auth_headers):
    strategy = await _create_strategy(client, auth_headers)
    response = await client.get(
        f"/api/v1/strategies/{strategy['id']}/backtests",
        headers=auth_headers,
    )
    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 0
    assert body["items"] == []


async def test_unknown_strategy_is_404(client, auth_headers):
    response = await client.get(
        "/api/v1/strategies/00000000-0000-0000-0000-000000000000",
        headers=auth_headers,
    )
    assert response.status_code == 404


async def test_decay_uses_latest_200_outcomes_of_selected_version_and_mode(client, auth_headers, admin_user, db_session):
    import datetime as dt
    import uuid

    from aion.models import Strategy, StrategyVersion, TradeOutcome
    from aion.models.base import utcnow
    from aion.services.strategy_governance import collect_strategy_ledger_metrics

    strategy = Strategy(name="version-bound", user_id=admin_user.id)
    db_session.add(strategy)
    await db_session.flush()
    version = StrategyVersion(strategy_id=strategy.id, version=1)
    db_session.add(version)
    await db_session.flush()
    strategy.active_version_id = version.id
    await db_session.commit()

    url = f"/api/v1/strategies/{strategy.id}/decay-check"
    response = await client.post(url, json={"consecutive_losses": 99}, headers=auth_headers)
    assert response.json()["status"] == "PENDING_EVIDENCE"
    now = utcnow()
    for idx in range(205):
        mode = "TESTNET" if idx == 202 else "PAPER"
        saved_version = uuid.uuid4() if idx == 203 else version.id
        saved_strategy = uuid.uuid4() if idx == 204 else strategy.id
        pnl = -1 if idx < 201 else 1
        db_session.add(TradeOutcome(
            mode=mode, user_id=admin_user.id, strategy_id=saved_strategy, strategy_version_id=saved_version,
            symbol="BTCUSDT", position_side="LONG", quantity=1, entry_price=2, exit_price=2+pnl,
            pnl_usd=pnl, exit_reason="MANUAL", opened_at=now, closed_at=now+dt.timedelta(seconds=idx),
        ))
    await db_session.flush()
    args = {"db": db_session, "strategy_id": strategy.id, "user_id": admin_user.id}
    paper = await collect_strategy_ledger_metrics(**args)
    assert (paper["trades"], paper["consecutive_losses"], paper["realized_pnl"]) == (200, 0, -198)
    live = await collect_strategy_ledger_metrics(**args, mode="TESTNET")
    assert live["trades"] == 1 and live["realized_pnl"] == 1
