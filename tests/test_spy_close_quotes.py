"""SPY closing estimate uses native paired OpenD quotes, never an execution API."""

import asyncio
import sys
import threading
from collections import deque
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from app.integrations import gex_market_data, spy_close_quotes
from app.integrations.spy_close_quotes import SpyCloseDataError, SpyCloseQuotes
from app.services.trading_calendar import ET

_SLOT = datetime(2026, 12, 18, 13, 25, tzinfo=ET)
_SPOT = 725.0


class Frame(list):
    def to_dict(self, orient):
        assert orient == "records"
        return list(self)


class Quotes:
    def __init__(self):
        self.now = _SLOT + timedelta(seconds=6)
        self.strikes = [i / 2 for i in range(1380, 1521)]
        self.chains = []
        self.batches = []
        self.closed = 0
        self.overrides = {}
        self.by_code = {}

    def get_option_chain(self, code, *, start, end):
        assert code == "US.SPY" and start == end == self.now.date().isoformat()
        self.chains.append(start)
        chain = Frame()
        for k in self.strikes:
            for side in ("CALL", "PUT"):
                symbol = f"US.SPY{self.now:%y%m%d}{side[0]}{round(k * 1000)}"
                row = dict(
                    stock_owner=code,
                    code=symbol,
                    strike_time=start,
                    strike_price=k,
                    option_type=side,
                    suspension=False,
                )
                chain.append(row)
                self.by_code[symbol] = row
        chain.extend(
            [
                dict(chain[0], code="US.QQQ261218C725000", stock_owner="US.QQQ"),
                dict(chain[1], code="US.SPY261221P725000", strike_time="2026-12-21"),
            ]
        )
        return 0, chain

    def get_market_snapshot(self, codes):
        self.batches.append(codes)
        assert codes[0] == "US.SPY" and len(codes) == len(set(codes)) <= 100
        time = self.now.strftime("%Y-%m-%d %H:%M:%S")
        stock = dict(code="US.SPY", last_price=_SPOT + 0.02, update_time=time, suspension=False)
        stock.update(self.overrides.get("spot", {}))
        frame = Frame([stock])
        for code in codes[1:]:
            assert code.startswith(f"US.SPY{self.now:%y%m%d}")
            row = self.by_code[code]
            k = row["strike_price"]
            side = row["option_type"]
            quote = dict(
                row,
                option_contract_size=100.0,
                last_price=2.50,
                volume=1000,
                option_valid=True,
                option_strike_price=k,
                option_gamma=0.03,
                option_open_interest=200 if side == "CALL" else 100,
                update_time=time,
            )
            quote.update(self.overrides.get((k, side), {}))
            frame.append(quote)
        return 0, frame

    def close(self):
        self.closed += 1


@pytest.fixture
def quotes(monkeypatch):
    context = Quotes()
    sdk = SimpleNamespace(
        RET_OK=0,
        SysConfig=SimpleNamespace(enable_console_log=lambda value: None),
        OpenQuoteContext=lambda **kwargs: context,
    )
    monkeypatch.setitem(sys.modules, "moomoo", sdk)
    monkeypatch.setattr(spy_close_quotes, "_now", lambda: context.now)
    monkeypatch.setattr(gex_market_data, "_MOOMOO_CHAIN_CALLS", deque())
    return context


@pytest.mark.asyncio
async def test_bounded_batch_and_daily_listing_with_minute_recovery(quotes):
    feed = SpyCloseQuotes("localhost", 11111)
    result = await feed.fetch(_SLOT, _SPOT)
    assert result.spot == _SPOT and result.timestamp_et == _SLOT and result.ticker == "SPY"
    assert result.included_contracts == 98 and result.skipped_contracts == 0
    assert result.net_gex == pytest.approx(49 * (200 - 100) * 0.03 * _SPOT**2)
    assert result.zero_gamma is None
    assert result.by_strike[0].strike == 713 and result.by_strike[-1].strike == 737
    assert len(quotes.batches[0]) == 99
    assert await feed.fetch(_SLOT, _SPOT) is result
    quotes.now += timedelta(minutes=1)
    with pytest.raises(SpyCloseDataError, match="ALREADY_ATTEMPTED"):
        await feed.fetch(_SLOT + timedelta(minutes=1), _SPOT + 1)
    recovered = _SLOT + timedelta(minutes=6)
    quotes.now = recovered + timedelta(seconds=12)
    assert (await feed.fetch(recovered, _SPOT)).timestamp_et == recovered
    assert len(quotes.chains) == 1 and len(quotes.batches) == quotes.closed == 2
    monday = _SLOT + timedelta(days=3)
    quotes.now = monday + timedelta(seconds=9)
    assert (await feed.fetch(monday, _SPOT)).expirations[0].expiration == monday.date()
    assert len(quotes.chains) == 2 and len(quotes.batches) == quotes.closed == 3


@pytest.mark.asyncio
async def test_invalid_and_stale_wings_removed_as_pairs(quotes):
    quotes.overrides = {
        (719, "CALL"): {"option_gamma": float("nan"), "option_implied_volatility": 30.0},
        (720, "CALL"): {"option_open_interest": None},
        (721, "PUT"): {"option_strike_price": 1},
        (722, "CALL"): {"update_time": "2026-12-18 13:20:00"},
        (723, "CALL"): {"option_contract_size": 10},
        (724, "PUT"): {"option_open_interest": float("inf")},
        (727, "PUT"): {"strike_time": "2026-12-19"},
        (728, "CALL"): {"option_type": "PUT"},
        (729, "PUT"): {"option_valid": False},
        (730, "CALL"): {"stock_owner": "US.QQQ"},
        (731, "PUT"): {"option_open_interest": 0},
    }
    snapshot = await SpyCloseQuotes("", 0).fetch(_SLOT, _SPOT)
    assert snapshot.skipped_contracts == 2 * len(quotes.overrides)
    assert not set(snapshot.listed_strikes).intersection(k for k, _ in quotes.overrides)
    assert all(level.call_gex > 0 > level.put_gex for level in snapshot.by_strike)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("key", "fields"),
    [
        ("spot", {"last_price": float("inf")}),
        ("spot", {"update_time": "2026-12-18 13:24:50"}),
        ("spot", {"update_time": "2026-12-18 13:26:07"}),
        ("spot", {"suspension": True}),
        ((725, "CALL"), {"update_time": "2026-12-18 13:23:33"}),
        ((725, "CALL"), {"option_gamma": 0}),
        ((725, "PUT"), {"option_open_interest": -2}),
        ((725, "CALL"), {"last_price": None}),
        ((725, "PUT"), {"volume": 0}),
    ],
)
async def test_no_stale_spot_or_unpaired_near_money_retries(quotes, key, fields):
    quotes.overrides[key] = fields
    feed = SpyCloseQuotes("", 0)
    with pytest.raises(SpyCloseDataError, match="STALE|COVERAGE"):
        await feed.fetch(_SLOT, _SPOT)
    with pytest.raises(SpyCloseDataError, match="ALREADY_ATTEMPTED"):
        await feed.fetch(_SLOT, _SPOT)
    assert len(quotes.batches) == len(quotes.chains) == quotes.closed == 1


@pytest.mark.asyncio
async def test_outside_market_and_invalid_bar_skipped_before_io(quotes):
    feed = SpyCloseQuotes("", 0)
    for slot in (
        _SLOT.replace(hour=16),
        _SLOT.replace(hour=9, minute=32),
        _SLOT.replace(month=11, day=27, hour=13),  # early close
        _SLOT + timedelta(days=1),
        _SLOT.replace(second=1),
    ):
        quotes.now = slot + timedelta(seconds=5)
        with pytest.raises(SpyCloseDataError, match="SLOT_INVALID"):
            await feed.fetch(slot, _SPOT)
    quotes.now = _SLOT + timedelta(seconds=91)
    with pytest.raises(SpyCloseDataError, match="SLOT_INVALID"):
        await feed.fetch(_SLOT, _SPOT)
    with pytest.raises(SpyCloseDataError, match="INPUT_INVALID"):
        await feed.fetch(_SLOT, float("nan"))
    assert not quotes.chains and not quotes.batches


@pytest.mark.asyncio
async def test_incomplete_chain_and_rate_gate_never_send_batch(quotes):
    feed = SpyCloseQuotes("", 0, reserve_snapshot=lambda: False)
    original, quotes.strikes = quotes.strikes, [725, 726, 727]
    with pytest.raises(SpyCloseDataError, match="CHAIN_INSUFFICIENT"):
        await feed.fetch(_SLOT, _SPOT)
    quotes.strikes = original
    quotes.now += timedelta(minutes=5)
    with pytest.raises(SpyCloseDataError, match="SNAPSHOT_BUDGET"):
        await feed.fetch(_SLOT + timedelta(minutes=5), _SPOT)
    assert quotes.closed == 2 and not quotes.batches


@pytest.mark.asyncio
async def test_cancelled_waiter_cannot_start_overlapping_sdk_worker(quotes):
    started, release = threading.Event(), threading.Event()
    original = quotes.get_market_snapshot

    def slow(codes):
        started.set()
        release.wait(timeout=3)
        return original(codes)

    quotes.get_market_snapshot = slow
    feed = SpyCloseQuotes("", 0)
    task = asyncio.create_task(feed.fetch(_SLOT, _SPOT))
    try:
        assert await asyncio.to_thread(started.wait, 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        with pytest.raises(SpyCloseDataError, match="BUSY"):
            await feed.fetch(_SLOT, _SPOT)
    finally:
        release.set()


@pytest.mark.asyncio
async def test_sdk_details_are_sanitized(quotes):
    def rejected(codes):
        raise RuntimeError("diagnostic payload")

    quotes.get_market_snapshot = rejected
    with pytest.raises(SpyCloseDataError) as exc:
        await SpyCloseQuotes("", 0).fetch(_SLOT, _SPOT)
    assert str(exc.value) == exc.value.code == "SPY_OPEND_UNAVAILABLE"
    assert quotes.closed == 1


@pytest.mark.asyncio
async def test_cumulative_volumes_use_only_exact_valid_pairs_from_existing_batch(quotes):
    quotes.overrides = {
        (722, "CALL"): {"volume": None},
        (723, "PUT"): {"volume": 1.5},
        (723.5, "CALL"): {"volume": False},
        (724, "PUT"): {"volume": float("inf")},
        (725, "CALL"): {"volume": 1982.0},
        (725, "PUT"): {"volume": 1691},
        (726.5, "CALL"): {"volume": 0},
        (727, "PUT"): {"volume": -1},
        (728, "PUT"): {"volume": float("nan")},
        (729, "CALL"): {"option_gamma": None},
        (730, "PUT"): {"update_time": "2026-12-18 13:20:00"},
    }
    feed = SpyCloseQuotes("", 0)
    snapshot = await feed.fetch(_SLOT, _SPOT)
    volumes = feed.volumes(snapshot)
    assert volumes["725"] == [1982, 1691]
    assert volumes["726.5"] == [0, 1000]
    assert not volumes.keys() & {"722", "723", "723.5", "724", "727", "728", "729", "730"}
    assert all(type(n) is int for pair in volumes.values() for n in pair)
    assert feed.volumes(replace(snapshot)) == {}
    volumes["725"][0] = 0
    assert feed.volumes(await feed.fetch(_SLOT, _SPOT))["725"] == [1982, 1691]
    assert len(quotes.batches) == len(quotes.chains) == 1


@pytest.mark.asyncio
async def test_no_volume_carryover_on_new_cycle_or_failed_read(quotes):
    feed = SpyCloseQuotes("", 0)
    first = await feed.fetch(_SLOT, _SPOT)
    assert feed.volumes(first)["726"] == [1000, 1000]
    quotes.now += timedelta(minutes=5)
    assert feed.volumes(first) == {}
    quotes.overrides = {(726, "PUT"): {"volume": None}, (725, "CALL"): {"volume": 1234}}
    second = await feed.fetch(_SLOT + timedelta(minutes=5), _SPOT)
    assert feed.volumes(first) == {}
    assert "726" not in feed.volumes(second)
    assert feed.volumes(second)["725"] == [1234, 1000]
    quotes.now += timedelta(minutes=5)
    quotes.overrides = {"spot": {"suspension": True}}
    with pytest.raises(SpyCloseDataError, match="STALE"):
        await feed.fetch(_SLOT + timedelta(minutes=10), _SPOT)
    assert feed.volumes(second) == {}
    assert len(quotes.batches) == 3
