from __future__ import annotations

import datetime as dt
from decimal import Decimal

import pytest
from conftest import TRADER_PASSWORD, TRADER_USERNAME

from aion.models.account import AccountSnapshot, PositionSnapshot
from aion.models.base import utcnow

pytestmark = pytest.mark.asyncio(loop_scope="session")


async def test_missing_token_is_rejected(client):
    response = await client.get("/api/v1/account/overview")
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "UNAUTHORIZED"


async def test_invalid_token_is_rejected(client):
    response = await client.get(
        "/api/v1/auth/me",
        headers={"Authorization": "Bearer not-a-real-token"},
    )
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "UNAUTHORIZED"


async def test_account_queries_use_owned_mode_and_latest_batch(
    client, auth_headers, admin_user, trader_user, login, db_session
):
    now = utcnow()
    old = now - dt.timedelta(minutes=10)
    db_session.add_all([
        AccountSnapshot(user_id=admin_user.id, mode="TESTNET", captured_at=old, total_wallet_balance=30),
        AccountSnapshot(user_id=admin_user.id, mode="TESTNET", captured_at=now, total_wallet_balance=31),
        AccountSnapshot(user_id=trader_user.id, mode="TESTNET", captured_at=now, total_wallet_balance=50),
        AccountSnapshot(user_id=admin_user.id, mode="MAINNET", captured_at=old, total_wallet_balance=90),
        PositionSnapshot(
            user_id=admin_user.id, mode="TESTNET", captured_at=old,
            symbol="BTCUSDT", position_side="LONG", quantity=1, entry_price=100,
        ),
        PositionSnapshot(
            user_id=trader_user.id, mode="TESTNET", captured_at=now,
            symbol="BTCUSDT", position_side="LONG", quantity=2, entry_price=100,
        ),
    ])
    await db_session.commit()
    trader_headers = await login(TRADER_USERNAME, TRADER_PASSWORD)
    for headers, expected_balance, expected_positions in [
        (auth_headers, 31, []), (trader_headers, 50, ["BTCUSDT"]),
    ]:
        overview = await client.get("/api/v1/account/overview?mode=TESTNET", headers=headers)
        positions = await client.get("/api/v1/account/positions?mode=TESTNET", headers=headers)
        assert overview.status_code == positions.status_code == 200
        body = overview.json()
        assert Decimal(body["account"]["total_wallet_balance"]) == expected_balance
        assert body["account"]["open_positions"] == len(expected_positions)
        assert [position["symbol"] for position in body["positions"]] == expected_positions
        assert body["positions"] == positions.json()["positions"]
    mainnet = await client.get("/api/v1/account/overview?mode=MAINNET", headers=auth_headers)
    assert mainnet.status_code == 200
    assert Decimal(mainnet.json()["account"]["total_wallet_balance"]) == 90
    assert mainnet.json()["stale"] is True
    unavailable = await client.get("/api/v1/account/overview?mode=MAINNET", headers=trader_headers)
    assert unavailable.json()["has_data"] is False


async def test_system_control_requires_admin(client, trader_user, login):
    headers = await login(TRADER_USERNAME, TRADER_PASSWORD)
    response = await client.post(
        "/api/v1/system/controls",
        json={"action": "STOP_NEW_TRADES", "enabled": True},
        headers=headers,
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "FORBIDDEN"


async def test_read_endpoints_require_authentication(client):
    for path in (
        "/api/v1/system/status",
        "/api/v1/risk/policy",
        "/api/v1/strategies",
        "/api/v1/trading/orders",
    ):
        response = await client.get(path)
        assert response.status_code == 401, path
