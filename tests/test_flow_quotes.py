from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest

from app.integrations.flow_quotes import (
    ETF_FUTURES,
    SYMBOLS,
    FlowQuotes,
    OptionQuote,
    PollQuotes,
    contract_code,
    entry_spread_ok,
)
from app.services.flow_universe import ACTIVE_SYMBOLS
from app.services.trading_calendar import ET

NOW = datetime(2026, 12, 10, 9, 33, 10, tzinfo=ET)
SPY = "US.SPY261211C705000"
NVDA = "US.NVDA261211P150000"
GLD = "US.GLD261211P402000"


def _feed(now=NOW):
    context = Mock(
        spec=[
            "subscribe",
            "get_cur_kline",
            "get_market_snapshot",
            "get_option_expiration_date",
            "close",
        ]
    )
    context.subscribe.return_value = (0, None)
    sdk = SimpleNamespace(
        RET_OK=0,
        SysConfig=Mock(),
        SubType=SimpleNamespace(K_1M="K_1M"),
        Session=SimpleNamespace(RTH="RTH"),
        KLType=SimpleNamespace(K_1M="K_1M"),
        AuType=SimpleNamespace(NONE="NONE"),
        OpenQuoteContext=Mock(return_value=context),
    )
    return FlowQuotes("127.0.0.1", 11111, sdk=sdk, clock=lambda: now), context


def _bar(code, minute):
    return {
        "time_key": f"2026-12-10 09:{minute}:00",
        "code": code,
        "open": 101.0,
        "high": 102.0,
        "low": 100.0,
        "close": 101.5,
        "volume": 14,
    }


def _snapshot(code, **changes):
    return {
        "code": code,
        "bid_price": 1.90,
        "ask_price": 1.95,
        "update_time": "2026-12-10 09:33:08",
        "bid_vol": 3,
        "ask_vol": 4,
        "suspension": False,
        "option_valid": True,
        **changes,
    }


def test_contract_selection_uses_the_next_strict_friday_and_half_up():
    assert contract_code("SPY", "CALL", 704.5, NOW.date()) == SPY
    assert contract_code("SPY", "CALL", 703.5, NOW.date()) == "US.SPY261211C704000"
    assert contract_code("nvda", "put", 147.5, NOW.date()) == NVDA
    assert contract_code("QQQ", "PUT", 650.49, date(2026, 12, 11)) == "US.QQQ261218P650000"
    assert contract_code("QQQ", "CALL", 651.5, NOW.date()) == "US.QQQ261211C652000"
    assert contract_code("gld", "put", 401.5, NOW.date()) == GLD
    assert contract_code("AMD", "CALL", 202.49, date(2026, 12, 11)) == "US.AMD261218C200000"
    for symbol in ("SPX", "SPXW", "MNQ", "NQ", "MES", "ES", "MGC", "GC"):
        with pytest.raises(ValueError):
            contract_code(symbol, "CALL", 6000, NOW.date())


@pytest.mark.asyncio
async def test_futures_are_display_references_only():
    assert SYMBOLS == ("SPY", "QQQ", "NVDA", "AMD", "TSLA", "AAPL", "MSFT", "GLD")
    assert ETF_FUTURES == {"SPY": "MES / ES", "QQQ": "MNQ / NQ", "GLD": "MGC / GC"}
    feed, ctx = _feed()
    for label in ETF_FUTURES.values():
        for symbol in label.split(" / "):
            assert await feed.select(symbol, "PUT", 402, NOW) is None
            assert await feed.quotes([f"US.{symbol}261211P402000"], NOW) == {}
    assert not ctx.mock_calls


@pytest.mark.asyncio
async def test_retired_gold_skips_opend_and_cannot_reenter_through_a_mixed_batch():
    feed, ctx = _feed()
    assert await feed.expirations("GLD", NOW) == ()
    assert await feed.select("gld", "PUT", 401.5, NOW) is None
    assert await feed.quotes([GLD], NOW) == {}
    poll = PollQuotes(feed)
    assert await poll.select_budget("GLD", "PUT", 402, NOW, budget=500, quality=True) is None
    assert not ctx.mock_calls
    feed._sdk.OpenQuoteContext.assert_not_called()
    ctx.get_market_snapshot.return_value = 0, pd.DataFrame([_snapshot(GLD), _snapshot(SPY)])
    assert list(await poll.quotes([SPY, GLD], NOW)) == [SPY]
    ctx.get_market_snapshot.assert_called_once_with([SPY])


@pytest.mark.asyncio
async def test_rth_closed_minutes_only_batched_subscription_and_cache():
    feed, ctx = _feed()

    def read(code, num, ktype, autype):
        assert (num, ktype, autype) == (390, "K_1M", "NONE")
        rows = [_bar(code, t) for t in range(30, 35)]
        return 0, pd.DataFrame(rows)

    ctx.get_cur_kline.side_effect = read
    bars = await feed.bars(NOW.astimezone(UTC))
    assert tuple(bars) == ACTIVE_SYMBOLS == ("SPY", "QQQ", "NVDA", "AMD", "TSLA", "AAPL", "MSFT")
    assert [b.ts.minute for b in bars["SPY"]] == [31, 32, 33]
    assert bars["SPY"][-1].ts == NOW.replace(second=0)
    assert bars["SPY"][-1].volume == 14
    bars["SPY"].clear()
    assert len((await feed.bars(NOW))["SPY"]) == 3
    assert ctx.get_cur_kline.call_count == len(ACTIVE_SYMBOLS)
    assert len((await feed.bars(NOW + timedelta(minutes=1)))["SPY"]) == 4
    ctx.subscribe.assert_called_once_with(
        [f"US.{s}" for s in ACTIVE_SYMBOLS], ["K_1M"], subscribe_push=False, session="RTH"
    )
    await feed.close()
    ctx.close.assert_called_once_with()


@pytest.mark.asyncio
async def test_gaps_duplicates_bad_prices_and_stale_symbols_do_not_contaminate_others():
    feed, ctx = _feed()

    def read(code, *_):
        rows = [_bar(code, t) for t in (31, 32, 33)]
        if code == "US.QQQ":
            rows.pop(1)
        if code == "US.AMD":
            rows.insert(1, rows[0])
        if code == "US.MSFT":
            rows[1]["low"] = 103
        if code == "US.NVDA":
            rows[0]["code"] = "US.SPY"
        if code == "US.AAPL":
            rows.pop()
        if code == "US.TSLA":
            rows[0]["volume"] = float("nan")
        return 0, pd.DataFrame(rows)

    ctx.get_cur_kline.side_effect = read
    assert list(await feed.bars(NOW)) == ["SPY"]
    assert await feed.bars(NOW + timedelta(minutes=1)) == {}


@pytest.mark.asyncio
async def test_no_requests_on_weekends_or_after_early_close():
    feed, ctx = _feed()
    for stamp in (NOW.replace(day=12), datetime(2026, 11, 27, 13, 1, tzinfo=ET)):
        assert await feed.bars(stamp) == {}
        assert await feed.select("SPY", "CALL", 705, stamp) is None
    assert not ctx.mock_calls


@pytest.mark.asyncio
async def test_select_confirms_exact_contract_and_batches_tracking():
    feed, ctx = _feed()
    ctx.get_market_snapshot.return_value = 0, pd.DataFrame([_snapshot(NVDA), _snapshot(SPY)])
    selected = await feed.select("SPY", "CALL", 704.5, NOW.astimezone(UTC))
    assert selected == OptionQuote(
        SPY,
        1.90,
        1.95,
        NOW.replace(second=8),
        "SPY",
        date(2026, 12, 11),
        705,
        "CALL",
        bid_size=3,
        ask_size=4,
    )
    ctx.get_market_snapshot.assert_called_once_with([SPY])
    tracked = await feed.quotes(
        [SPY, NVDA, SPY, "US.SPXW261211C705000", "US.SPY261204C705000", "bad"], NOW
    )
    ctx.get_market_snapshot.assert_called_with([SPY, NVDA])
    assert tracked[SPY] == selected
    assert tracked[NVDA].strike == 150 and tracked[NVDA].side == "PUT"
    assert await feed.select("QQQ", "PUT", 601, NOW) is None
    assert await feed.select("ES", "PUT", 6000, NOW) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("delta", "theta", "expected"),
    [
        (-0.51, -0.08, (-0.51, -0.08)),
        (float("nan"), 0.0, (None, 0.0)),
        ("-0.45", float("inf"), (-0.45, None)),
        (float("-inf"), "invalid", (None, None)),
    ],
)
async def test_select_reads_optional_greeks_from_the_same_snapshot(delta, theta, expected):
    feed, ctx = _feed()
    row = _snapshot(NVDA, option_delta=delta, option_theta=theta)
    ctx.get_market_snapshot.return_value = 0, pd.DataFrame([row])
    selected = await feed.select("NVDA", "PUT", 147.5, NOW)
    assert selected is not None and selected.symbol == "NVDA"
    assert (selected.delta, selected.theta) == expected
    ctx.get_market_snapshot.assert_called_once_with([NVDA])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes",
    [
        {"update_time": None},
        {"update_time": "2026-12-10 09:33:11"},
        {"update_time": "2026-12-10 09:32:54"},
        {"bid_price": 0, "last_price": 1.92},
        {"bid_price": None},
        {"ask_price": None},
        {"ask_price": float("inf")},
        {"ask_price": 1.80},
        {"ask_price": float("nan")},
        {"bid_vol": 0},
        {"suspension": True},
        {"option_valid": False},
    ],
)
async def test_invalid_or_stale_snapshot_never_becomes_a_quote(changes):
    feed, ctx = _feed()
    ctx.get_market_snapshot.return_value = 0, pd.DataFrame([_snapshot(SPY, **changes)])
    assert await feed.quotes([SPY], NOW) == {}
    assert await feed.select("SPY", "CALL", 705, NOW) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(("delay", "fresh"), [(13, True), (13.000001, False)])
async def test_freshness_is_checked_when_response_arrives(delay, fresh):
    feed, ctx = _feed(NOW + timedelta(seconds=delay))
    ctx.get_market_snapshot.return_value = 0, pd.DataFrame([_snapshot(SPY)])
    quote = await feed.select("SPY", "CALL", 705, NOW)
    assert (quote is not None) is fresh


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ask", "acceptable"), [(2.07, True), (2.08, True), (2.080001, False), (2.40, False)]
)
async def test_select_keeps_wide_books_and_entry_spread_includes_exact_boundary(ask, acceptable):
    feed, ctx = _feed()
    row = _snapshot(SPY, bid_price=1.92, ask_price=ask)
    ctx.get_market_snapshot.return_value = 0, pd.DataFrame([row])
    quote = await feed.select("SPY", "CALL", 705, NOW)
    assert quote is not None and (quote.bid, quote.ask) == (1.92, ask)
    assert entry_spread_ok(quote) is acceptable
    assert (await feed.quotes([SPY], NOW))[SPY] == quote


@pytest.mark.asyncio
async def test_ambiguous_quotes_are_discarded():
    feed, ctx = _feed()
    row = _snapshot(SPY, bid_price=1.92, ask_price=2.08)
    ctx.get_market_snapshot.return_value = 0, pd.DataFrame([row, _snapshot(SPY), _snapshot(NVDA)])
    assert list(await feed.quotes([SPY, NVDA], NOW)) == [NVDA]


@pytest.mark.asyncio
async def test_no_stale_fallback_on_failure_and_snapshot_rate_cap():
    feed, ctx = _feed()
    ctx.get_market_snapshot.side_effect = [
        ConnectionError("unreachable"),
        (-1, "not listed"),
        *[(0, pd.DataFrame([_snapshot(SPY)]))] * 18,
    ]
    assert await feed.quotes([SPY], NOW) == {}
    ctx.close.assert_called_once_with()
    assert await feed.quotes([SPY], NOW) == {}
    for _ in range(18):
        assert SPY in await feed.quotes([SPY], NOW)
    assert await feed.quotes([SPY], NOW) == {}
    assert ctx.get_market_snapshot.call_count == 20


@pytest.mark.asyncio
@pytest.mark.parametrize("fallback", [False, True])
async def test_opening_read_cache_prior_tail_and_shorter_gateway_fallback(fallback):
    feed, ctx = _feed()
    feed.opening_enabled = True
    sizes = []

    def read(code, count, *args):
        sizes.append((code, count))
        if count == 800 and fallback:
            return -1, "unavailable"
        yesterday = [
            _bar(code, 30) | {"time_key": f"2026-12-09 {t}:00"}
            for t in ("15:56", "15:57", "15:58", "15:59", "16:00")
        ]
        return 0, pd.DataFrame(yesterday + [_bar(code, t) for t in range(31, 36)])

    ctx.get_cur_kline.side_effect = read
    rows = await feed.bars(NOW)
    assert len(rows["SPY"]) == 3
    assert set(feed.prior_bars) == {"SPY", "QQQ"}
    assert all(code != "US.GLD" for code, _ in sizes)
    assert len(feed.prior_bars["SPY"]) == 5
    assert len((await feed.bars(NOW + timedelta(minutes=1)))["QQQ"]) == 4
    assert sizes.count(("US.SPY", 800)) == 1
    assert sizes.count(("US.SPY", 390)) == 1 + fallback
    assert sizes.count(("US.NVDA", 390)) == 2
    assert ctx.subscribe.call_count == 1
