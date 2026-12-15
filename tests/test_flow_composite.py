"""Causality, directional symmetry and missing data in shadow scores."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from app.integrations.flow_quotes import OptionQuote
from app.services.flow_composite import DEFAULT_WEIGHTS, score_composite
from app.services.flow_strategy import Bar, Signal
from app.services.flow_weighted import ACTIVE, TREND, candidates
from app.services.trading_calendar import ET

END = datetime(2026, 12, 7, 10, 40, tzinfo=ET)
MINUTE = timedelta(minutes=1)
CALL = Signal("first", END, "CALL", 100, 98, 103, 15, "")
PUT = replace(CALL, strategy="trend", direction="PUT", stop=102, target=97)
BOOK = OptionQuote(
    "US.AMD261211C100000",
    0.98,
    1.02,
    END,
    "AMD",
    END.date() + timedelta(days=4),
    100,
    "CALL",
    delta=0.45,
    theta=-0.15,
    bid_size=100,
    ask_size=100,
)


def bars(slope=1, volume=2_000):
    rows = []
    for i in range(-20, 1):
        price = 100 + i * slope
        rows.append(Bar(END + i * MINUTE, price, price, price, price, 1000 if i else volume))
    return rows


@pytest.mark.parametrize("plan", [ACTIVE, TREND])
def test_real_w1_candidate_print_only(plan):
    rows = [Bar(END + i * MINUTE, 100, 100.3, 99.7, 100, 1000) for i in range(-69, 0)]
    rows.append(Bar(END, 100, 100.8, 99.9, 100.7, 1700))
    item = next(candidates(rows, plan.family, require_equity_cost=False))
    technical = item.score(plan.profile)
    score = score_composite(
        item.qualified(plan), rows, technical=technical, market={"SPY": bars(), "QQQ": bars(-1)}
    )
    assert score.components == {
        "technical": technical,
        "momentum": 92.5,
        "liquidity": None,
        "greeks": None,
        "reward_risk": pytest.approx(75),
        "market": 50,
    }
    assert score.missing == ("liquidity", "greeks")
    assert score.coverage == score.available_weight == 75
    assert score.total == pytest.approx((technical * 40 + 92.5 * 15 + 75 * 15 + 50 * 5) / 75)


def test_full_book_and_directional_symmetry():
    call = score_composite(CALL, bars(), technical=80, market={"QQQ": bars()}, quote=BOOK)
    put = score_composite(
        PUT,
        bars(-1),
        technical=80,
        market={"QQQ": bars(-1)},
        quote=replace(BOOK, code="US.AMD261211P100000", side="PUT", delta=-0.45),
    )
    assert call == put
    assert call.missing == ()
    assert call.coverage == call.available_weight == 100
    assert call.components["liquidity"] == pytest.approx(75)
    assert call.components["greeks"] == pytest.approx(95)
    assert call.total == pytest.approx(84)
    worse = replace(
        BOOK,
        bid=0.96,
        ask=1.04,
        bid_size=1,
        expiry=END.date() + timedelta(days=1),
        theta=-0.4,
        delta=0.3,
    )
    other = score_composite(CALL, bars(), technical=80, quote=worse)
    for key in ("liquidity", "greeks"):
        assert other.components[key] < call.components[key]


def test_no_future_bar_or_quote_or_late_received_snapshot():
    rows = bars()
    later = rows + [Bar(END + MINUTE, 1, 1, 1, 1, 1e9)]
    prefix = score_composite(CALL, rows, technical=70, market={"SPY": rows})
    now = END + timedelta(seconds=5)
    for quote in (
        replace(BOOK, timestamp=now),
        replace(BOOK, received_at=now),
        replace(BOOK, timestamp=END - timedelta(seconds=16)),
        replace(BOOK, bid=1.03),
        replace(BOOK, side="PUT"),
        replace(BOOK, symbol="AAPL"),
    ):
        assert prefix == score_composite(
            CALL, later, technical=70, market={"SPY": later}, quote=quote, symbol="AMD"
        )
    live = score_composite(
        CALL,
        later,
        technical=70,
        market={"SPY": later},
        quote=replace(BOOK, received_at=now),
        as_of=now.astimezone(UTC),
    )
    assert live.coverage == 100
    assert live.components["momentum"] == live.components["market"] == 100
    with pytest.raises(ValueError):
        score_composite(CALL, rows, technical=70, as_of=END - MINUTE)


def test_incomplete_measurements_and_benchmark_selection():
    rows = bars()
    market = {"SPY": rows, "QQQ": bars(-1)}
    for sym, expected in (("SPY", 0), ("QQQ", 100), ("AMD", 50), ("GLD", None)):
        result = score_composite(CALL, rows, technical=70, market=market, symbol=sym)
        assert result.components["market"] == expected
    partial = replace(BOOK, theta=None, ask_size=None)
    result = score_composite(CALL, rows[1:], technical=70, market={"SPY": rows[:-1]}, quote=partial)
    assert result.missing == ("momentum", "liquidity", "greeks", "market")
    assert result.coverage == 55
    for bad in (
        rows[:-3] + rows[-2:],
        [replace(b, volume=0) for b in rows],
        [*rows[:-1], replace(rows[-1], volume=float("nan"))],
    ):
        assert score_composite(CALL, bad, technical=70).components["momentum"] is None
    observed = replace(partial, volume=10000)
    result = score_composite(CALL, bars(0, 1000), technical=70, quote=observed)
    assert result.components["liquidity"] == pytest.approx(75)
    assert result.components["greeks"] is None
    assert result.components["momentum"] == 50


def test_reward_risk_and_weight_overrides():
    only_risk = {name: int(name == "reward_risk") for name in DEFAULT_WEIGHTS}
    for stop, target, expected in (
        (98, 104, 100),
        (98, 110, 100),
        (98, 102, 50),
        (100, 103, 0),
        (102, 103, 0),
        (98, 100, 0),
        (98, 97, 0),
        (98, float("nan"), None),
    ):
        signal = replace(CALL, stop=stop, target=target)
        result = score_composite(signal, [], technical=80, weights=only_risk)
        assert result.total == expected
        assert result.coverage == (100 if expected is not None else 0)
    score = score_composite(CALL, [], technical=80, weights={"technical": 15})
    assert score.total == 77.5
    assert score.coverage == 40
    for invalid in (
        dict.fromkeys(DEFAULT_WEIGHTS, 0),
        {"typo": 1},
        {"market": -1},
        {"market": float("nan")},
    ):
        with pytest.raises(ValueError):
            score_composite(CALL, [], technical=80, weights=invalid)
