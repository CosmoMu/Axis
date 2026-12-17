"""Local-only snapshots collected beside existing FLOW plans."""

import json
from datetime import datetime, timedelta
from decimal import Decimal
from time import monotonic
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.integrations.flow_quotes import FlowQuotes, PollQuotes
from app.services.flow import advance
from app.services.flow_journal import FlowJournal
from app.services.flow_plan import premium_targets
from app.services.flow_strategy import Bar
from app.services.flow_universe import ACTIVE_SYMBOLS, session_symbols
from app.services.flow_weighted import ACTIVE, TREND
from app.services.trading_calendar import ET

STAMP = datetime(2026, 12, 15, 10, 40, tzinfo=ET)
NOW = STAMP.replace(second=8)
CLOSE = STAMP.replace(hour=16, minute=0)
MINUTE = timedelta(minutes=1)
MAIN = "US.SPY261218C101000"
THIN = "US.SPY261218C102000"
EXPENSIVE = "US.SPY261216C101000"
CHEAP = "US.SPY261216C102000"
ONE = "US.SPY261222C101000"
LIMIT = "US.SPY261222C102000"


def _bars():
    flat = [Bar(STAMP - i * MINUTE, 100, 100.3, 99.7, 100, 1000) for i in range(69, -1, -1)]
    return {"QQQ": flat, "SPY": flat[:-1] + [Bar(STAMP, 100, 100.8, 99.9, 100.7, 1700)]}


def _book(code, ask, now=NOW, size=20):
    return dict(
        code=code,
        update_time=now.strftime("%Y-%m-%d %H:%M:%S"),
        bid_price=round(ask - 0.01, 2),
        ask_price=ask,
        bid_vol=size,
        ask_vol=size,
        option_delta=0.45,
        option_theta=-0.1,
        volume=123,
        option_open_interest=456,
    )


def _ok(*rows):
    return 0, SimpleNamespace(to_dict=lambda _: rows)


@pytest.fixture
def desk(tmp_path):
    ctx = Mock(spec=["get_option_expiration_date", "get_market_snapshot", "close"])
    ctx.get_option_expiration_date.return_value = (
        0,
        {"strike_time": ["2026-12-16", "2026-12-18", "2026-12-22"]},
    )
    sdk = SimpleNamespace(RET_OK=0, SysConfig=Mock(), OpenQuoteContext=Mock(return_value=ctx))
    fixture = SimpleNamespace(now=NOW, ctx=ctx, path=tmp_path / "2026-12-15.jsonl")
    feed = FlowQuotes("localhost", 11111, sdk=sdk, clock=lambda: fixture.now)
    assert feed.journal is None and PollQuotes(feed).journal is None
    feed.journal = FlowJournal(tmp_path)
    fixture.feed = feed
    yield fixture
    feed.journal._writer.shutdown()


def _records(desk):
    desk.feed.journal._writer.submit(lambda: None).result(timeout=3)
    return [json.loads(line) for line in desk.path.read_text().splitlines()]


def _restart(desk):
    desk.feed.journal._writer.shutdown()
    desk.feed.journal = FlowJournal(desk.path.parent)


async def _poll(desk, state, bars, plan=ACTIVE, *, poll=None, targets=None):
    await advance(
        state,
        bars,
        poll or PollQuotes(desk.feed),
        desk.now,
        CLOSE,
        plan=plan,
        weighted=True,
        quotes_only=True,
        budgeted=True,
        targets=targets,
    )


@pytest.mark.asyncio
async def test_all_competing_books_and_held_observations_reuse_existing_requests(desk):
    desk.ctx.get_market_snapshot.return_value = _ok(
        _book(MAIN, 1),
        _book(THIN, 0.50, size=1),
        _book(EXPENSIVE, 6.40),
        _book(CHEAP, 0.49),
        _book(ONE, 1, size=1),
    )
    poll, bars = PollQuotes(desk.feed), _bars()
    first, trend = {}, {}
    await _poll(desk, first, bars, poll=poll)
    await _poll(desk, trend, bars, TREND, poll=poll)
    await desk.feed.sample_shadow(desk.now)
    desk.ctx.get_market_snapshot.assert_called_once()
    assert first["trades"][0]["code"] == trend["trades"][0]["code"] == MAIN
    desk.now += MINUTE
    desk.ctx.get_market_snapshot.return_value = _ok(_book(MAIN, 1.01, desk.now))
    bars["SPY"].append(Bar(STAMP + MINUTE, 100.7, 100.8, 100.6, 100.7, 1000))
    poll = PollQuotes(desk.feed)
    await _poll(desk, first, bars, poll=poll)
    await _poll(desk, trend, bars, TREND, poll=poll)
    assert desk.ctx.get_market_snapshot.call_count == 2
    desk.ctx.get_market_snapshot.return_value = _ok(
        _book(THIN, 1.10, desk.now),
        _book(ONE, 1.02, desk.now),
    )
    await desk.feed.sample_shadow(desk.now)
    await desk.feed.sample_shadow(desk.now + timedelta(seconds=8))
    assert desk.ctx.get_market_snapshot.call_count == 3
    desk.ctx.get_market_snapshot.assert_called_with([THIN, ONE])
    initial, a, b, increment, held1, held2, sample = _records(desk)
    assert initial["kind"] == increment["kind"] == "bars"
    assert initial["watch_limit"] == increment["watch_limit"] == 300
    assert set(initial["series"]) == {"QQQ", "SPY"}
    assert list(increment["series"]) == ["SPY"] and len(increment["series"]["SPY"]) == 1
    for event, held, plan in [(a, held1, ACTIVE), (b, held2, TREND)]:
        assert event["kind"] == "candidate" and event["version"] == 1
        assert event["watch_limit"] == 300
        assert event["plan"] == held["plan"] == plan.key
        assert event["selected"] == MAIN and event["rvol"] == 1.7
        assert (event["minimum"], event["budget"], event["total_target"]) == (300, 500, 500)
        assert f"{event['technical']}/100" in event["signal"]["reason"]
        assert event["context"] == initial["series"]
        assert len(event["bars"]) == 70
        quotes = {q["code"]: q for q in event["books"]}
        assert set(quotes) == {MAIN, THIN, EXPENSIVE, CHEAP, ONE}
        assert quotes[THIN]["ask_size"] == 1 and quotes[MAIN]["open_interest"] == 456
        assert quotes[MAIN]["timestamp"] == quotes[MAIN]["received_at"] == NOW.isoformat()
        assert quotes[MAIN]["expiry"] == "2026-12-18"
        assert held["kind"] == "held" and held["signal"] == event["signal"]
        assert held["books"][0]["ask"] == 1.01
    assert sample["kind"] == "sample" and sample["requested"] == [THIN, ONE]
    assert [q["code"] for q in sample["books"]] == [THIN, ONE]
    assert "journal" not in first and "journal" not in trend


@pytest.mark.asyncio
@pytest.mark.parametrize("plan", [ACTIVE, TREND])
async def test_inclusive_premium_limit_does_not_filter_candidates_or_later_quotes(desk, plan):
    request = desk.ctx.get_market_snapshot
    request.return_value = _ok(
        _book(CHEAP, 0.49),
        _book(THIN, 0.50, size=1),
        _book(ONE, 1.01, size=1),
        _book(LIMIT, 3.00),
        _book(EXPENSIVE, 3.01),
    )
    state = {}
    await _poll(desk, state, _bars(), plan)
    await desk.feed.sample_shadow(desk.now)
    request.assert_called_once()
    desk.now += MINUTE
    request.return_value = _ok(_book(LIMIT, 3.40, desk.now))
    await desk.feed.sample_shadow(desk.now)
    assert request.call_count == 2
    request.assert_called_with([THIN, ONE, LIMIT])
    _, candidate, sample = _records(desk)
    assert candidate["plan"] == plan.key
    assert candidate["selected"] == state["trades"][0]["code"]
    assert len(candidate["books"]) == 5
    assert sample["books"][0]["ask"] == 3.40


@pytest.mark.asyncio
@pytest.mark.parametrize("restart", [False, True])
async def test_overlapping_signal_reuses_only_fresh_books_even_outside_entry_band(desk, restart):
    request = desk.ctx.get_market_snapshot
    request.return_value = _ok(_book(THIN, 2.10, size=1), _book(CHEAP, 0.75, size=1))
    bars = _bars()
    await _poll(desk, {}, bars)
    await desk.feed.sample_shadow(desk.now)
    desk.now += MINUTE
    bars["SPY"].append(Bar(STAMP + MINUTE, 100.7, 101.6, 100.6, 101.5, 2000))
    request.return_value = _ok(
        _book(THIN, 3.10, desk.now),
        _book(CHEAP, 0.80, desk.now - timedelta(seconds=9)),
    )
    await _poll(desk, {}, bars, TREND)
    if restart:
        _restart(desk)
    request.return_value = _ok()
    await desk.feed.sample_shadow(desk.now)
    assert request.call_count == 3
    request.assert_called_with([CHEAP])


@pytest.mark.asyncio
async def test_restart_reuses_held_and_sampled_books_until_original_deadline(desk):
    request = desk.ctx.get_market_snapshot
    request.return_value = _ok(_book(MAIN, 1), _book(THIN, 2.10, size=1))
    state, bars = {}, _bars()
    await _poll(desk, state, bars)
    desk.now += MINUTE
    request.return_value = _ok(_book(MAIN, 1.01, desk.now))
    bars["SPY"].append(Bar(STAMP + MINUTE, 100.7, 100.8, 100.6, 100.7, 1000))
    await _poll(desk, state, bars)
    _restart(desk)
    request.return_value = _ok()
    await desk.feed.sample_shadow(desk.now)
    assert request.call_count == 3
    request.assert_called_with([THIN])
    _restart(desk)
    await desk.feed.sample_shadow(desk.now + timedelta(seconds=8))
    assert request.call_count == 3  # Even an empty sample consumed this minute's batch.
    desk.now = NOW + 15 * MINUTE
    _restart(desk)
    await desk.feed.sample_shadow(desk.now)
    request.assert_called_with([MAIN, THIN])
    desk.now += MINUTE
    _restart(desk)
    await desk.feed.sample_shadow(desk.now)
    assert request.call_count == 4


@pytest.mark.asyncio
async def test_restart_restores_only_live_ranked_watches_on_worker_thread(desk):
    desk.ctx.get_market_snapshot.return_value = _ok(_book(THIN, 1.01, size=1))
    await _poll(desk, {}, _bars(), TREND)
    _, candidate = _records(desk)
    code = "US.PLTR261218C102000"
    with desk.path.open("a") as file:
        for symbol in ("PLTR", "F"):
            candidate["symbol"] = symbol
            candidate["books"][0].update(code=code.replace("PLTR", symbol), symbol=symbol)
            file.write(json.dumps(candidate) + "\n")
    _restart(desk)
    desk.now += MINUTE
    log = desk.feed.journal
    await log.restore(desk.now)  # First restart poll could still be waiting for the ranking.
    with session_symbols(["PLTR"]):
        log.bars(desk.now, dict.fromkeys(("F", "PLTR", "GLD", "MU"), _bars()["SPY"]))
        await log.restore(desk.now)
        assert log.due(desk.now) == [THIN, code]
    row = _records(desk)[-1]
    assert row["universe"] == [*ACTIVE_SYMBOLS, "PLTR"]
    assert set(row["series"]) == {"MU", "PLTR"}


@pytest.mark.asyncio
async def test_restart_skips_retired_gold_without_rewriting_history(desk):
    request = desk.ctx.get_market_snapshot
    request.return_value = _ok(_book(THIN, 1.01, size=1))
    await _poll(desk, {}, _bars(), TREND)
    _, candidate = _records(desk)
    candidate["symbol"] = "GLD"
    candidate["books"][0].update(code="US.GLD261218C336000", symbol="GLD")
    with desk.path.open("a") as file:
        file.write(json.dumps(candidate) + "\n")
    _restart(desk)
    desk.now += MINUTE
    request.return_value = _ok()
    await desk.feed.sample_shadow(desk.now)
    request.assert_called_with([THIN])
    *_, old, sample = _records(desk)
    assert old == candidate
    assert sample["requested"] == [THIN]


@pytest.mark.asyncio
async def test_restart_ignores_damaged_or_future_rows_and_never_exposes_data(desk, caplog):
    request = desk.ctx.get_market_snapshot
    request.return_value = _ok(_book(THIN, 1.01, size=1))
    await _poll(desk, {}, _bars(), TREND)
    _, candidate = _records(desk)
    future = NOW + 2 * MINUTE
    candidate["signal"]["ts"] = future.replace(second=0).isoformat()
    candidate["at"] = future.isoformat()
    candidate["books"][0]["code"] = MAIN
    with desk.path.open("a") as file:
        file.write('{"private"\n' + json.dumps(candidate) + "\n")
    _restart(desk)
    desk.now += MINUTE
    request.return_value = _ok()
    await desk.feed.sample_shadow(desk.now)
    request.assert_called_with([THIN])
    assert "private" not in caplog.text


def test_batch_limit_does_not_starve_overflow(desk):
    log = desk.feed.journal
    for i in range(402):
        log._until[str(i)] = STAMP + 15 * MINUTE
        log._observed[str(i)] = STAMP
    first = log.due(NOW + MINUTE)
    assert len(first) == 400 and not log.due(NOW + MINUTE)
    second = log.due(NOW + 2 * MINUTE)
    assert len(second) == 400 and len(set(first + second)) == 402


@pytest.mark.asyncio
async def test_no_production_pick_still_tracks_affordable_alternatives_through_deadline(desk):
    desk.ctx.get_market_snapshot.return_value = _ok(_book(THIN, 0.85, size=1), _book(EXPENSIVE, 6))
    state = {}
    await _poll(desk, state, _bars())
    assert not state["trades"] and state["skipped"] == 1
    desk.now += 15 * MINUTE
    desk.ctx.get_market_snapshot.return_value = _ok(_book(THIN, 1.10, desk.now))
    await desk.feed.sample_shadow(desk.now)
    desk.now += MINUTE
    await desk.feed.sample_shadow(desk.now)
    assert desk.ctx.get_market_snapshot.call_count == 2
    desk.ctx.get_market_snapshot.assert_called_with([THIN])
    _, candidate, sample = _records(desk)
    assert candidate["selected"] is None and len(candidate["books"]) == 2
    assert sample["books"][0]["ask"] == 1.10


@pytest.mark.asyncio
async def test_bars_without_positions_late_coverage_and_no_book_when_cap_too_low(desk):
    bars, state = _bars(), {}
    await _poll(desk, state, {"QQQ": bars["QQQ"]})
    await _poll(desk, state, bars, targets=premium_targets(Decimal("100")))
    await _poll(desk, state, bars)
    desk.ctx.get_market_snapshot.assert_not_called()
    first, late, signal = _records(desk)
    assert list(first["series"]) == ["QQQ"] and list(late["series"]) == ["SPY"]
    assert signal["skip"] == "CAP" and not signal["books"] and signal["selected"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("condition", ["busy", "quota", "offline", "invalid", "error", "stale"])
async def test_sampling_omits_unavailable_prices_without_retries_or_disconnect(desk, condition):
    request = desk.ctx.get_market_snapshot
    request.return_value = _ok(_book(THIN, 0.75, size=1), _book(ONE, 1, size=1))
    await _poll(desk, {}, _bars())
    desk.now += MINUTE
    if condition == "busy":
        desk.feed._lock.acquire()
    elif condition == "quota":
        desk.feed._snapshots.extend([monotonic()] * 7)
    elif condition == "offline":
        desk.feed._context = None
    elif condition == "invalid":
        request.return_value = -1, "invalid stock"
    elif condition == "error":
        request.side_effect = RuntimeError("private")
    try:
        await desk.feed.sample_shadow(desk.now)
        await desk.feed.sample_shadow(desk.now)
    finally:
        if condition == "busy":
            desk.feed._lock.release()
    assert request.call_count == (1 if condition in {"busy", "quota", "offline"} else 2)
    desk.ctx.close.assert_not_called()
    sample = _records(desk)[-1]
    assert sample["kind"] == "sample" and sample["books"] == []


@pytest.mark.asyncio
async def test_write_failure_does_not_change_alert_or_expose_provider_errors(desk, caplog):
    desk.feed.journal.directory = desk.path
    desk.path.write_text("private")
    desk.ctx.get_market_snapshot.return_value = _ok(_book(MAIN, 1))
    state = {}
    await _poll(desk, state, _bars())
    desk.feed.journal._writer.submit(lambda: None).result(timeout=3)
    assert state["trades"][0]["code"] == MAIN and desk.path.read_text() == "private"
    assert "event=flow_journal_failed" in caplog.text and str(desk.path) not in caplog.text
