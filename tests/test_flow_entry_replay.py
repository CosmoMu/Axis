"""Guard the print-only experiment and the separate executable-book screen."""

from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from app.integrations.flow_quotes import (
    FlowQuotes,
    OptionQuote,
    PollQuotes,
    budget_codes,
    commission,
    entry_codes,
    entry_rank,
    near_codes,
)
from app.services.flow_etf_quotes import pick_etf
from app.services.flow_plan import premium_targets
from app.services.flow_strategy import Bar, Signal
from app.services.flow_universe import session_symbols
from app.services.flow_weighted import breakout_volume
from app.services.trading_calendar import ET
from scripts import flow_entry_replay as replay

TS = datetime(2026, 12, 10, 10, 9, tzinfo=ET)
DAY = TS.date()
NOW = TS.replace(second=8)
FRI = date(2026, 12, 11)
SIGNAL = Signal("trend", TS, "PUT", 121.4, 122, 120.5, 15, "")
Q = OptionQuote(
    "US.NVDA261211P121000",
    1.48,
    1.5,
    NOW,
    "NVDA",
    FRI,
    121,
    "PUT",
    delta=-0.45,
    theta=-0.14,
    bid_size=3,
    ask_size=4,
)


def test_quantity_fee_is_per_order_and_zero_action_is_not_a_sale():
    assert [float(commission(i)) for i in (0, 1, 2, 3)] == [0, 1, 1.30, 1.95]
    plan = dict(
        qty=2,
        remaining=0,
        exit_qty=2,
        events=[
            dict(action="ADD", qty=1, price=1.6),
            dict(action="TP1", qty=1, price=1.9),
            dict(action="TP2", qty=0, price=2.2),
        ],
    )
    flow = replay.cashflow(dict(plan=plan, entry=1.5, exit=2))
    assert flow == dict(gross=130, commission=4.6, net=125.4, half=120.15, stress=114.9)


def test_complete_volume_baseline_excludes_trigger_and_future():
    history = [Bar(TS + i * timedelta(minutes=1), 1, 1, 1, 1, 100) for i in range(22)]
    history[20] = replace(history[20], volume=125)
    history[21] = replace(history[21], volume=100000)
    assert breakout_volume(history, 20) == 1.25 and breakout_volume(history, 19) == 0


def test_expanded_grid_keeps_existing_strikes_without_itm_or_duplicates():
    keys = entry_codes("NVDA", "PUT", 121.4, DAY)
    assert len(keys) == len(set(keys)) and Q.code in keys
    assert "US.NVDA261211P117500" in keys
    assert "US.NVDA261211P122000" not in keys
    assert "US.NVDA261211P117500" not in near_codes("NVDA", "PUT", 121.4, DAY)
    assert "US.NVDA261211C122000" in entry_codes("NVDA", "CALL", 121.4, DAY)
    assert not entry_codes("NVDA", "PUT", 121.4, DAY, expiry=DAY)


@pytest.mark.parametrize(
    ("side", "spot", "expected"),
    [("CALL", 52.538, "C53000"), ("PUT", 47.1, "P47000")],
)
def test_empty_coarse_grid_keeps_nearby_whole_dollar_strike(side, spot, expected):
    args = ("CRWV", side, spot, DAY)
    assert budget_codes(*args) == ()
    assert near_codes(*args) == entry_codes(*args) == (f"US.CRWV261211{expected}",)
    for offset in (-1, 0, 8):
        expiry = DAY + timedelta(days=offset)
        assert not near_codes(*args, expiry=expiry)
        assert not entry_codes(*args, expiry=expiry)


def test_no_integer_fallback_for_invalid_search_or_outside_one_percent():
    for symbol, side, spot in (
        ("SPXW", "CALL", 52.538),
        ("CRWV", "BAD", 52.538),
        ("CRWV", "CALL", 50.2),
        ("CRWV", "PUT", 47.49),
        ("CRWV", "CALL", 0),
        ("CRWV", "CALL", float("nan")),
        ("CRWV", "PUT", float("inf")),
    ):
        assert not entry_codes(symbol, side, spot, DAY)
        assert not near_codes(symbol, side, spot, DAY)


@pytest.mark.asyncio
@pytest.mark.parametrize("response", ["fresh", "missing", "pre_trigger", "low_delta"])
async def test_hot_stock_uses_confirmed_expiry_and_requires_real_eligible_book(response):
    now = datetime(2026, 12, 22, 14, 12, 9, tzinfo=ET)
    close = now.replace(hour=16, minute=0, second=0)
    expiry = date(2026, 12, 24)
    signal = Signal("trend", now.replace(second=0), "CALL", 52.538, 52.2, 53.1, 15, "")
    book = replace(
        Q,
        code="US.CRWV261224C53000",
        symbol="CRWV",
        expiry=expiry,
        strike=53,
        side="CALL",
        delta=0.28 if response == "low_delta" else 0.45,
        timestamp=now - timedelta(seconds=10) if response == "pre_trigger" else now,
        received_at=now,
    )
    source = AsyncMock(spec=FlowQuotes)
    source.expirations.return_value = (expiry, date(2026, 12, 29))
    source.quotes.return_value = {} if response == "missing" else {book.code: book}
    args = (PollQuotes(source), premium_targets(Decimal(1000)), "CRWV", signal, now, close)
    assert await pick_etf(*args) is None
    source.expirations.assert_not_awaited()
    with session_symbols(("CRWV",)):
        result = await pick_etf(*args)
        assert result == (book if response == "fresh" else None)
    source.expirations.assert_awaited_once_with("CRWV", now)
    source.quotes.assert_awaited_once_with([book.code, "US.CRWV261229C53000"], now)


@pytest.mark.parametrize(
    "bad",
    [
        dict(bid_size=1),
        dict(ask_size=1),
        dict(delta=-0.29),
        dict(delta=-0.61),
        dict(bid=1.44),
        dict(theta=-15),
    ],
)
def test_cost_filter_eliminates_unusable_contracts(bad):
    def rank(q):
        return entry_rank(121.4, q.strike, q.ask, Decimal(300), Decimal(500), signal=SIGNAL, book=q)

    assert rank(Q) is not None
    assert rank(replace(Q, **bad)) is None


@pytest.mark.asyncio
async def test_cost_filter_ranks_only_matching_returned_quotes_and_checks_target_net_of_fees():
    source = AsyncMock(spec=FlowQuotes)
    source.expirations.return_value = (FRI,)
    other = replace(Q, code="US.NVDA261211P120000", strike=120, bid=1.49)
    source.quotes.return_value = {q.code: q for q in (Q, other)}
    poll = PollQuotes(source)

    # Narrower spread offsets one more dollar of strike distance.
    async def pick(s):
        return await poll.select_budget(
            "NVDA",
            "PUT",
            s.reference,
            NOW,
            budget=500,
            minimum=300,
            total_target=500,
            signal=s,
            quality=True,
        )

    assert await pick(SIGNAL) == other
    assert await pick(replace(SIGNAL, target=121.28)) is None
    source.quotes.assert_awaited_once()


def test_print_only_selection_cannot_use_later_availability(tmp_path):
    s = SIGNAL
    t = replay.Trigger("NVDA", [], 0, s, 1.3)
    path = tmp_path / "data.json"
    path.write_text('{"2026-12-10 10:09:00":0.10,"2026-12-10 10:10:00":1.50}')
    choices = {f"{Q.code}-{DAY}.json": path}
    choice, n = replay.pick(t, choices, "cost")
    assert n == 1 and choice[3] == 1.5
    assert replay.observed(path, TS + timedelta(minutes=1)) is None
    assert replay.pick(t, choices, "old") == (None, 0)


@pytest.mark.parametrize("bid, reason", [(1.10, "REVERSAL"), (1.05, "PREMIUM_SL")])
def test_replay_combined_stop_uses_first_trigger(tmp_path, bid, reason):
    bars = [
        Bar(TS + i * timedelta(minutes=1), 121.6, 121.7, 121.5, 121.6, 100) for i in range(-20, 3)
    ]
    bars[20] = replace(bars[20], low=121.3, close=121.4)
    t = replay.Trigger("NVDA", bars, 20, SIGNAL, 1.3)
    path = tmp_path / "book.json"
    path.write_text(f'{{"2026-12-10 10:11:00":{bid},"2026-12-10 10:12:00":1.20}}')
    choice = (0, Q.code, path, 1.50, replay._parse_contract(Q.code, DAY))
    result = replay.replay(t, choice, "confirm30")
    assert result["reason"] == reason
    assert result["exit"] == (1.20 if reason == "REVERSAL" else 1.05)
