"""Reproducible FLOW selection, causal feature calculation and historical display."""

from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from app.services.flow_strategy import Bar
from app.services.flow_weighted import (
    ACTIVE,
    FACTORS,
    FAMILIES,
    WEIGHTS,
    Plan,
    candidates,
    detect_weighted,
)
from app.services.trading_calendar import ET
from scripts import flow_weighted_preview as preview
from scripts.flow_weighted_backtest import rank

MINUTE = timedelta(minutes=1)
START = datetime(2026, 12, 7, 9, 31, tzinfo=ET)


def series():
    bars = [Bar(START + i * MINUTE, 100, 100.3, 99.7, 100, 1000) for i in range(390)]
    bars[69] = Bar(bars[69].ts, 100, 100.8, 99.9, 100.7, 1700)
    return bars


def test_w1_weights_and_training_lock():
    assert ACTIVE.key == "W1/first/impulse/65/15"
    assert len(FAMILIES) * len(WEIGHTS) * 2 * 2 == 120
    assert all(len(w) == len(FACTORS) and sum(w) == 100 for w in WEIGHTS.values())
    for spec in (
        ("x", "equal", 65, 15),
        ("first", "y", 65, 15),
        ("first", "equal", -1, 10),
        ("trend", "equal", 80, 99),
    ):
        with pytest.raises(ValueError):
            Plan(*spec)
    segment = dict(n=15, stress_mean=2)
    a = dict(
        early=segment,
        middle=dict(n=45, stress_mean=-1),
        train=dict(n=60, days=40, symbols=4, largest_share=0.7, stress_mean=0, dd=120),
    )
    assert rank(a) == (-1, 0, -120)
    assert rank({**a, "check": {"n": 999, "net": 1e8}}) == rank(a)
    for field, value in [("n", 59), ("days", 39), ("symbols", 3), ("largest_share", 0.71)]:
        assert rank({**a, "train": {**a["train"], field: value}}) is None
    assert rank({**a, "early": {"n": 14}}) is None


def test_prefix_score_and_trigger_cannot_see_future():
    rows = series()
    rows[69] = replace(rows[69], volume=1100)  # Below the relative volume threshold.
    at = rows[:70]
    signal = detect_weighted(at)
    assert signal and signal.strategy == "first"
    assert signal.max_minutes == 15
    assert "开盘 30 分钟" in signal.reason and "CCI动量" in signal.reason
    rows[70] = replace(rows[70], high=500, close=450, volume=1e8)
    item = next(candidates(rows, "first"))
    assert item.qualified(ACTIVE) == signal
    assert item.score("impulse") == 70
    assert item.score("equal") == 60
    assert detect_weighted(at, Plan("first", "equal", 65, 15)) is None
    assert detect_weighted(at, Plan("first", "impulse", 80, 15)) is None
    assert detect_weighted(at, Plan("first", "impulse", 65, 10)).max_minutes == 10
    assert detect_weighted(rows[:30]) is None
    assert detect_weighted(rows[:71]) is None


def test_invalid_session_and_out_of_hours_never_return_stale_trigger():
    valid = series()[:70]
    assert detect_weighted(valid)
    assert detect_weighted([replace(b, ts=b.ts.replace(tzinfo=None)) for b in valid])
    assert detect_weighted([]) is None
    for wrong in (
        valid[1:],
        valid[:10] + valid[11:],
        valid + valid[-1:],
        valid + [replace(valid[-1], ts=START.replace(hour=17))],
        [replace(valid[0], volume=float("nan"))] + valid[1:],
    ):
        assert detect_weighted(wrong) is None


@pytest.mark.asyncio
async def test_historical_prints_only_reprice_corresponding_completed_rehearsal():
    rows = series()
    trigger = rows[69].ts
    row = dict(
        status="matched",
        code="US.AMD261211C100000",
        ts=trigger.isoformat(),
        reference=100.7,
        reason="TIME",
        exit_trigger=rows[84].ts.isoformat(),
        entry_minute=rows[70].ts.isoformat(),
        exit_minute=rows[85].ts.isoformat(),
        entry=5.93,
        exit=6.11,
        net=3.96,
        stress=-8.08,
    )
    report = dict(plan=ACTIVE.key, demo=row)
    demo = await preview.rehearse("AMD", trigger, rows, report=report)
    assert "历史成交回放" in demo.entry.description
    assert "5.93" in demo.entry.fields[-1].value
    assert "6.11" not in str(demo.entry.to_dict())
    assert "+3.96" in demo.exit.fields[-2].value
    assert "-8.08" in demo.exit.fields[-1].value
    for change in (
        dict(net=111),
        dict(status="missing_exit"),
        dict(code="mismatch"),
        dict(exit_minute=rows[86].ts.isoformat()),
    ):
        with pytest.raises(ValueError):
            await preview.rehearse(
                "AMD", trigger, rows, report=dict(report, demo=dict(row, **change))
            )
