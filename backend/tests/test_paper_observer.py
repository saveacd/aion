import datetime as dt
from decimal import Decimal as D

import pytest

from aion.services.paper_observer import _profile, is_new_observation_candle, paper_signal_for


def test_trend_paper_signal_requires_two_consecutive_confirmations():
    assert paper_signal_for("trend_confirmation", [0.5], 0.18) == "FLAT"
    assert paper_signal_for("trend_confirmation", [0.5, -0.6], 0.18) == "FLAT"
    assert paper_signal_for("trend_confirmation", [0.5, 0.6], 0.18) == "LONG"
    assert paper_signal_for("trend_confirmation", [-0.5, -0.6], 0.18) == "SHORT"


def test_range_reversion_is_contrarian_and_thresholded():
    assert paper_signal_for("range_reversion", [0.1], 0.22) == "FLAT"
    assert paper_signal_for("range_reversion", [0.4], 0.22) == "SHORT"
    assert paper_signal_for("range_reversion", [-0.4], 0.22) == "LONG"


def test_defensive_paper_profile_reduces_notional_and_unknown_kind_is_flat():
    trend = _profile("trend_confirmation")
    defensive = _profile("high_volatility_defensive")
    assert defensive[0] < trend[0]
    assert paper_signal_for("unknown", [0.99], 0.1) == "FLAT"
    assert defensive == (D("0.20"), D("2"), D("4"))


def test_paper_session_never_backfills_candles_before_creation():
    started = dt.datetime(2026, 11, 24, 7, 30, tzinfo=dt.UTC)
    before = dt.datetime(2026, 11, 24, 7, 0, tzinfo=dt.UTC)
    at_start = started
    after = dt.datetime(2026, 11, 24, 8, 0, tzinfo=dt.UTC)
    assert not is_new_observation_candle(before, None, started)
    assert is_new_observation_candle(at_start, None, started)
    assert is_new_observation_candle(after, None, started)


def test_paper_session_resume_uses_strictly_newer_candles():
    started = dt.datetime(2026, 11, 24, 7, 0, tzinfo=dt.UTC)
    last = dt.datetime(2026, 11, 24, 8, 0, tzinfo=dt.UTC)
    assert not is_new_observation_candle(last, last, started)
    assert is_new_observation_candle(last + dt.timedelta(hours=1), last, started)


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("side", ["LONG", "SHORT"])
async def test_forward_funding_survives_close_late_publication_and_replay(db_session, admin_user, monkeypatch, side):
    from sqlalchemy import select

    from aion.core.db import get_sessionmaker
    from aion.models.market import MarketCandle, MarketFundingSettlement
    from aion.models.research import (
        PaperFundingCharge,
        PaperStrategySession,
        PaperTradeRecord,
        StrategyCandidate,
    )
    from aion.services.paper_funding import forward_funding_verified
    from aion.services.paper_observer import process_paper_sessions

    base = dt.datetime.now(dt.UTC).replace(hour=0, minute=0, second=0, microsecond=0) - dt.timedelta(days=2)
    step = dt.timedelta(minutes=15)

    def bar(index):
        t = base + index * step
        return MarketCandle(symbol="BTCUSDT", interval="15m", open_time=t,
                            close_time=t+step-dt.timedelta(milliseconds=1), open=100, close=100, low=100,
                            high=100, volume=1000, quote_volume=100000, is_final=True)

    def settlement(index, offset, rate):
        return MarketFundingSettlement(symbol="BTCUSDT", settled_at=base + index * step + dt.timedelta(minutes=offset), rate=D(rate))

    candidate = StrategyCandidate(user_id=admin_user.id, name="funding test", specification={"symbol":"BTCUSDT","interval":"15m"})
    db_session.add(candidate)
    await db_session.flush()
    session = PaperStrategySession(user_id=admin_user.id, candidate_id=candidate.id, name="test PAPER",
                                  initial_cash=10000, current_cash=10000, created_at=base+step,
                                  metrics={"engine":"AUTO_MARKET_PAPER_V1"})
    db_session.add_all([session, bar(0), bar(1), bar(2), settlement(1, 0, ".001"), settlement(3, 0, ".1")])
    await db_session.commit()
    monkeypatch.setattr("aion.services.paper_observer.paper_signal_for", lambda *a, **kw: side)
    factory = get_sessionmaker()
    await process_paper_sessions(factory)
    trade = await db_session.scalar(select(PaperTradeRecord).where(PaperTradeRecord.session_id == session.id))
    sign = 1 if side == "LONG" else -1
    assert trade.status == "OPEN" and trade.funding_paid == pytest.approx(sign*D(100)*trade.quantity*D(".001"))
    # At the next bar open the position exits. The boundary settlement belongs to that new bar.
    db_session.add(bar(3))
    await db_session.commit()
    monkeypatch.setattr("aion.services.paper_observer.paper_signal_for", lambda *a, **kw: "FLAT")
    await process_paper_sessions(factory)
    await db_session.refresh(trade)
    assert trade.status == "CLOSED"
    old_pnl = trade.pnl
    if side == "SHORT":
        await db_session.refresh(session)
        session.status = "STOPPED"
        session.metrics = {**session.metrics, "last_observer_poll": (dt.datetime.now(dt.UTC)-dt.timedelta(hours=9)).isoformat()}
    db_session.add(settlement(2, 1, "-.0005"))
    await db_session.commit()
    assert not await forward_funding_verified(db_session, session.id, "BTCUSDT", trade.opened_at, trade.closed_at)
    for _ in range(2):
        await process_paper_sessions(factory)
        await db_session.refresh(trade)
        await db_session.refresh(session)
        late = sign*D(100)*trade.quantity*D("-.0005")
        assert trade.pnl == pytest.approx(old_pnl-late, abs=D("1e-7"))
        assert session.current_cash == pytest.approx(D(10000)+trade.pnl, abs=D("1e-7"))
        charges = (await db_session.scalars(select(PaperFundingCharge).where(PaperFundingCharge.trade_id == trade.id))).all()
        assert len(charges) == 2
        assert sum(c.amount for c in charges) == trade.funding_paid
        assert await forward_funding_verified(db_session, session.id, "BTCUSDT", trade.opened_at, trade.closed_at)
