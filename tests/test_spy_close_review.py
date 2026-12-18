from datetime import date, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.bot import spy_close_board as board
from app.db.models import FlowSession, GuildConfig
from app.db.session import Database
from app.services import spy_close_review as review
from app.services.flow_strategy import _close
from app.services.spy_close_models import MODELS, VERSION
from app.services.spy_close_score import INITIAL, choose, ranking, score
from app.services.trading_calendar import ET

DAY = date(2026, 12, 18)
HALF = date(2026, 11, 27)
MIN = timedelta(minutes=1)


def series(day, winner="fusion"):
    end = _close(day)
    out = {}
    at = end.replace(hour=9, minute=35)
    while at < end:
        centers = dict.fromkeys(MODELS, 103.0)
        centers[winner] = 100.25
        out[at.strftime("%H:%M")] = dict(
            asof=at.isoformat(),
            updated=(at + 7 * timedelta(seconds=1)).isoformat(),
            center=103,
            version=VERSION,
            centers=centers,
        )
        at += 5 * MIN
    return out


def test_daily_matching_no_mixed_versions_or_replayed_stale_data():
    history = series(DAY)
    history["14:00"]["centers"].pop("drive")
    history["15:50"]["version"] = 1
    history["15:55"]["updated"] = _close(DAY).isoformat()
    r = score(DAY, 100.0, history)
    assert r["eligible"] and r["observations"] == 74 and r["expected"] == 77
    assert r["models"]["fusion"] == dict(mae=0.25, focus_mae=0.25, score=0.25)
    assert "15:55" not in r["published"] and "120" not in r["checkpoints"]
    assert score(DAY, 100.0, {"15:30": history["15:30"]})["eligible"] is False
    assert not score(DAY, 100.0, series(HALF))["eligible"]
    with pytest.raises(ValueError):
        score(DAY, float("nan"), history)


def test_half_day_refocuses_relative_to_close_and_balances_late_weight():
    history = series(HALF)
    for k in ("11:00", "12:00", "12:30", "12:45"):
        history[k]["centers"]["fusion"] = 101.25
    r = score(HALF, 100, history)
    assert r["expected"] == 41 and r["observations"] == 41
    assert len(r["checkpoints"]) == 4
    result = r["models"]["fusion"]
    assert result["focus_mae"] == 1.25
    assert result["score"] == pytest.approx((1.25 + 0.25 + 4 / 41) / 2, abs=0.000001)
    assert "12:45" in board._summary(r, _close(HALF) + 5 * MIN)


def test_forward_selection_excludes_same_day_undercoverage_and_duplicates():
    days = [date(2026, 12, d) for d in (11, 14, 15, 16, 17)]
    reports = [score(d, 100, series(d)) for d in days]
    assert choose(reports, days[-1])["model"] == "original"
    assert choose(reports[:4], DAY)["model"] == INITIAL
    assert choose(reports, DAY)["model"] == "fusion"
    reports += [score(DAY, 100, series(DAY, "gap")), reports[-1]]
    assert len(ranking(reports, DAY)["days"]) == 5
    reports[0]["eligible"] = False
    assert choose(reports, DAY)["model"] == INITIAL


async def seed(db, d):
    async with db.engine.begin() as conn:
        await conn.run_sync(GuildConfig.__table__.create)
        await conn.run_sync(FlowSession.__table__.create)
    async with db.session() as s:
        s.add(
            FlowSession(
                guild_id=1,
                session_date=d,
                payload={"receipts": {"x": 7}, "spy_close": {"history": series(d)}},
            )
        )
        await s.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("d", [DAY, HALF])
async def test_settlement_waits_for_real_day_label_and_restarts_once(monkeypatch, d):
    db = Database("sqlite+aiosqlite:///:memory:")
    await seed(db, d)
    fetch = AsyncMock(side_effect=[{}, {d: 100.0}])
    monkeypatch.setattr(review, "actual_closes", fetch)
    note = AsyncMock()
    monkeypatch.setattr(board.spy_close_delivery, "annotate", note)
    q = MagicMock(host="localhost", port=11111)
    monkeypatch.setattr(board.SpyCloseBoard, "_channel", lambda _: 1)

    def new():
        return board.SpyCloseBoard(MagicMock(), db, {"guild_id": 1}, q)

    b = new()
    try:
        now = _close(d) + 4 * MIN
        monkeypatch.setattr(board, "_now", lambda: now)
        b.schedule_review(now)
        await b._review
        fetch.assert_not_called()
        now += MIN
        b.schedule_review(now)
        await b._review
        note.assert_not_called()
        now += 5 * MIN
        b.schedule_review(now)
        await b._review
        note.assert_awaited_once()
        assert "实际收盘 $100.00" in note.await_args.args[-1]
        b = new()
        b.schedule_review(now)
        await b._review
        assert fetch.await_count == 2 and note.await_count == 1
        async with db.session() as s:
            p = (await s.get(FlowSession, (1, d))).payload
            assert p["receipts"] == {"x": 7}
            assert p["spy_close"]["review"]["eligible"]
            assert p["spy_close"]["ranking"]["best"] == "fusion"
            assert p["spy_close"]["following"]["model"] == (INITIAL if d == DAY else "original")
    finally:
        await b.close()
        await db.dispose()


@pytest.mark.asyncio
async def test_next_morning_recovers_previous_label_without_new_channel_delivery(monkeypatch):
    db = Database("sqlite+aiosqlite:///:memory:")
    await seed(db, DAY)
    monkeypatch.setattr(review, "actual_closes", AsyncMock(return_value={DAY: 100}))
    now = datetime(2026, 12, 21, 10, tzinfo=ET)
    try:
        assert await review.reconcile(db, 1, "localhost", 11111, now) == (False, None)
        assert (await review.decision(db, 1, now.date()))["days"] == 1
    finally:
        await db.dispose()


def test_delayed_delivery_and_mid_cycle_restart_are_not_backdated():
    history = series(DAY)
    history["14:00"]["delivered"] = _close(DAY).isoformat()
    history["15:00"] = dict(
        history["15:00"],
        asof=DAY.isoformat() + "T15:03:00-05:00",
        updated=DAY.isoformat() + "T15:03:16-05:00",
    )
    result = score(DAY, 100.0, history)
    assert result["observations"] == 75 and not result["eligible"]
    assert "14:00" not in result["published"]
    assert "15:00" not in result["published"] and "15:03" in result["published"]
