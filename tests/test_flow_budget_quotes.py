"""Option discovery and budget checks using only local quote fixtures."""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pandas as pd
import pytest

from app.integrations.flow_quotes import FlowQuotes, OptionQuote, PollQuotes, budget_codes
from app.services.trading_calendar import ET

NOW = datetime(2026, 12, 15, 10, 40, 8, tzinfo=ET)
FRIDAY = date(2026, 12, 18)
BOOK = OptionQuote("US.SPY261218C700000", 0.98, 1, NOW, "SPY", FRIDAY, 700, "CALL", 0.45)


def _book(strike=700, ask=1.0, delta=0.45):
    return replace(
        BOOK, code=f"US.SPY261218C{strike}000", strike=strike, bid=ask - 0.02, ask=ask, delta=delta
    )


def _poll(*books):
    source = AsyncMock(spec=FlowQuotes)
    source.quotes.return_value = {book.code: book for book in books}
    return PollQuotes(source)


def test_generated_keys_start_at_or_beyond_spot_and_use_inclusive_distance_limits():
    codes = budget_codes("spy", "call", 700.01, NOW.date())
    assert codes == tuple(f"US.SPY261218C{i}000" for i in range(701, 711))
    assert budget_codes("GLD", "PUT", 400, NOW.date()) == tuple(
        f"US.GLD261218P{i}000" for i in range(400, 393, -1)
    )
    assert budget_codes("amd", "put", 250, FRIDAY) == (
        "US.AMD261225P250000",
        "US.AMD261225P247500",
        "US.AMD261225P245000",
        "US.AMD261225P242500",
        "US.AMD261225P240000",
    )
    assert budget_codes("AMD", "CALL", 251.1, NOW.date())[0] == "US.AMD261218C252500"
    assert budget_codes("NVDA", "PUT", 177.49, NOW.date())[0] == "US.NVDA261218P175000"
    for value in (0, -1, float("nan"), float("inf")):
        assert not budget_codes("TSLA", "CALL", value, NOW.date())
    assert not budget_codes("SPXW", "PUT", 7000, NOW.date())
    assert not budget_codes("SPY", "LONG", 700, NOW.date())


@pytest.mark.asyncio
async def test_confirms_real_books_once_across_strategies_and_tracking():
    poll = _poll(_book(700, 2.8), _book(701, 1.4), _book(702, 1.1, None), _book(703, 1.0))
    for now in (NOW, NOW.astimezone(UTC)):
        assert await poll.select_budget("SPY", "CALL", 700, now, budget=600) == _book(703)
    codes = list(budget_codes("SPY", "CALL", 700, NOW.date()))
    assert await poll.quotes([codes[3], codes[-1]], NOW) == {codes[3]: _book(703)}
    poll.source.quotes.assert_awaited_once_with(codes, NOW)
    poll.source.select.assert_not_awaited()


@pytest.mark.asyncio
async def test_budget_is_required_and_default_minimum_is_three_hundred():
    poll = _poll(_book(700, 0.50))
    with pytest.raises(TypeError, match="budget"):
        await poll.select_budget("SPY", "CALL", 700, NOW)
    assert await poll.select_budget("SPY", "CALL", 700, NOW, budget=299.99) is None
    poll.source.quotes.assert_not_awaited()
    assert await poll.select_budget("SPY", "CALL", 700, NOW, budget=500) == _book(700, 0.50)
    assert await _poll(_book(700, 0.49)).select_budget("SPY", "CALL", 700, NOW, budget=None) is None


@pytest.mark.asyncio
async def test_custom_minimum_rounds_up_and_prefers_a_close_whole_contract_entry():
    # Five at $100 exactly match the target. Five at $101 would cost $505.
    poll = _poll(_book(700, 1.01), _book(701, 1.0))
    pick = await poll.select_budget("SPY", "CALL", 700, NOW, budget=600, minimum=500)
    assert pick == _book(701)
    poll = _poll(_book(700, 1.01), _book(701, 0.99))
    # Five at $99 cannot meet $500. Six at $99 and five at $101 both exceed $504.
    assert await poll.select_budget("SPY", "CALL", 700, NOW, budget=504, minimum=500) is None
    pick = await poll.select_budget("SPY", "CALL", 700, NOW, budget=505, minimum=500)
    assert pick == _book(700, 1.01)
    poll = _poll(_book(700, 5.0))
    assert await poll.select_budget("SPY", "CALL", 700, NOW, budget=500, minimum=500) == _book(
        700, 5.0
    )


@pytest.mark.asyncio
async def test_conditional_quote_has_no_invented_cap_and_reuses_the_same_book():
    # Two at $325 require $650 in premium, so a $3,000 account is insufficient.
    book = _book(700, 3.25)
    poll = _poll(book)
    args = ("SPY", "CALL", 700, NOW)
    assert await poll.select_budget(*args, minimum=500, budget=3000 * 0.2) is None
    assert await poll.select_budget(*args, minimum=500, budget=None) == book
    assert await poll.select_budget(*args, minimum=500, budget=3250 * 0.2) == book
    poll.source.quotes.assert_awaited_once()


@pytest.mark.asyncio
async def test_whole_contract_floor_uses_decimal_cost_and_the_exact_account_cap():
    poll = _poll(_book(700, 1.67))
    args = ("SPY", "CALL", 700, NOW)
    # Three contracts cost exactly $501, with no fourth contract required.
    assert await poll.select_budget(*args, minimum=500, budget=500.99) is None
    assert await poll.select_budget(*args, minimum=500, budget=501) == _book(700, 1.67)
    poll = _poll(_book(700, 2.50))
    assert await poll.select_budget(*args, minimum=500, budget=2500 * 0.2) == _book(700, 2.50)


@pytest.mark.asyncio
@pytest.mark.parametrize("cap", [None, 500, 1000, 25000])
async def test_minimum_prefers_splittable_nearby_liquid_quote_over_using_the_cap(cap):
    single = _book(700, 5)
    wide = replace(_book(701, 2.5), bid=2.33)
    tight = _book(702, 2.5)
    far = replace(_book(710, 2.5), bid=2.50)
    poll = _poll(single, wide, tight, far)
    assert await poll.select_budget("SPY", "CALL", 700, NOW, minimum=500, budget=cap) == tight


@pytest.mark.asyncio
async def test_no_cap_does_not_relax_contract_quality_or_reward_large_overshoots():
    args = ("SPY", "CALL", 700, NOW)
    poll = _poll(_book(700, 4.99), _book(701, 5.01))
    # Spending nearly twice the target just to split is not preferred.
    assert await poll.select_budget(*args, minimum=500, budget=None) == _book(701, 5.01)
    poll = _poll(
        _book(699, 2.50),
        _book(711, 2.50),
        _book(701, 2.50, 0.1),
        replace(_book(702, 2.50), bid=2.2),
        replace(_book(703, 2.50), timestamp=NOW - timedelta(minutes=1)),
    )
    assert await poll.select_budget(*args, minimum=500, budget=None) is None


@pytest.mark.asyncio
async def test_invalid_budgets_and_late_requests_make_no_calls():
    poll = _poll(BOOK)
    for cap, floor in (
        (500, 0),
        (2499.99 * 0.2, 500),
        (500, 501),
        (500, -1),
        (float("inf"), 500),
        (float("nan"), 500),
        (500, float("nan")),
        (None, 0),
        (None, -1),
        (None, float("inf")),
        (None, float("nan")),
    ):
        assert await poll.select_budget("SPY", "CALL", 700, NOW, budget=cap, minimum=floor) is None
    assert await poll.select_budget("SPY", "CALL", 700, NOW.replace(second=26), budget=500) is None
    assert await poll.select_budget("NQ", "CALL", 700, NOW, budget=500) is None
    poll.source.quotes.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes",
    [
        dict(delta=-0.4),
        dict(delta=0.249),
        dict(delta=0.651),
        dict(delta=float("nan")),
        dict(bid=0.9),
        dict(bid=1.01),
        dict(bid=0),
        dict(ask=float("nan")),
        dict(side="PUT"),
        dict(expiry=date(2026, 12, 25)),
        dict(strike=701),
        dict(symbol="QQQ"),
        dict(timestamp=NOW.replace(second=0) - timedelta(seconds=1)),
        dict(timestamp=NOW + timedelta(seconds=1)),
        dict(received_at=NOW + timedelta(seconds=16)),
        dict(timestamp=NOW.replace(second=24), received_at=NOW.replace(second=26)),
    ],
)
async def test_rejects_invalid_or_stale_books_and_never_substitutes_missing_data(changes):
    poll = _poll(replace(BOOK, **changes), _book(699), _book(711))
    assert await poll.select_budget("SPY", "CALL", 700, NOW, budget=500) is None


@pytest.mark.asyncio
async def test_put_delta_boundaries_and_missing_delta_fallback():
    for delta in (-0.25, -0.65, None, 0.4):
        book = replace(BOOK, code="US.SPY261218P700000", side="PUT", delta=delta)
        result = await _poll(book).select_budget("SPY", "PUT", 700, NOW, budget=500)
        assert result == (None if delta == 0.4 else book)


def _source(snapshot):
    context = Mock()
    context.get_market_snapshot.side_effect = snapshot
    sdk = SimpleNamespace(RET_OK=0, SysConfig=Mock(), OpenQuoteContext=Mock(return_value=context))
    return PollQuotes(FlowQuotes("localhost", 11111, sdk=sdk, clock=lambda: NOW)), context


@pytest.mark.asyncio
@pytest.mark.parametrize("error", ["not listed", "invalid code US.SPY261218C701000"])
async def test_opend_rejected_contract_is_isolated_and_valid_books_are_cached(error):
    def snapshot(codes):
        if "US.SPY261218C701000" in codes:
            return -1, error
        return 0, pd.DataFrame(
            [
                dict(
                    code=code,
                    bid_price=0.98,
                    ask_price=1,
                    update_time="2026-12-15 10:40:08",
                    option_delta=0.45,
                    option_contract_size=150 if code == BOOK.code else 100,
                )
                for code in codes
            ]
        )

    poll, context = _source(snapshot)
    for _ in range(2):
        result = await poll.select_budget("SPY", "CALL", 700, NOW, budget=500)
        assert result == _book(702)
    assert len(poll.source._snapshots) == context.get_market_snapshot.call_count
    assert 1 < len(poll.source._snapshots) <= 9


@pytest.mark.asyncio
async def test_rate_errors_do_not_fan_out_and_invalid_batches_cannot_bypass_cap():
    poll, context = _source(lambda _: (-1, "rate limited"))
    assert await poll.select_budget("SPY", "CALL", 700, NOW, budget=500) is None
    assert context.get_market_snapshot.call_count == 1
    poll, context = _source(lambda _: (-1, "not listed"))
    assert await poll.select_budget("SPY", "CALL", 700, NOW, budget=500) is None
    assert context.get_market_snapshot.call_count == 11


@pytest.mark.asyncio
async def test_checks_contract_metadata_and_freshness_after_error_isolation():
    def snapshot(codes):
        if len(codes) == 11:
            return -1, "not listed"
        row = dict(
            code=BOOK.code,
            bid_price=0.98,
            ask_price=1,
            update_time="2026-12-15 10:40:08",
            stock_owner="US.SPY",
            option_type="CALL",
            option_strike_price=700,
            strike_time="2026-12-18",
            option_delta=0.45,
        )
        return 0, pd.DataFrame([row, {**row, "code": _book(701).code}])

    poll, _ = _source(snapshot)
    assert await poll.select_budget("SPY", "CALL", 700, NOW, budget=500) == BOOK
    assert await poll.quotes([_book(701).code], NOW) == {}
    poll, _ = _source(snapshot)
    poll.source._clock = Mock(
        side_effect=[NOW, NOW, NOW.replace(second=24), NOW.replace(second=24)]
    )
    assert await poll.select_budget("SPY", "CALL", 700, NOW, budget=500) is None
