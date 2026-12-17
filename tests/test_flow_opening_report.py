"""Paired same-start morning comparisons use only the candidate-time journal."""

import csv
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from app.integrations.flow_quotes import OptionQuote
from app.services import flow_opening_report as report
from app.services import flow_portfolio as portfolio
from app.services.flow_journal import FlowJournal
from app.services.flow_opening_rules import ETFS, MODES, cut_time
from app.services.flow_plan import premium_targets
from app.services.flow_strategy import Bar, Signal
from app.services.flow_weighted import TREND
from app.services.trading_calendar import ET

TS = datetime(2026, 12, 10, 10, 17, tzinfo=ET)
MIN = timedelta(minutes=1)
EXP = (TS + timedelta(days=1)).date()


def context(at=TS, relation="aligned"):
    return dict(asof=cut_time(at).isoformat(), mode="base", relation=relation)


def ticket(symbol="SPY", at=TS, family="trend", relation="aligned", final=0.90):
    sig = Signal(family, at, "CALL", 121.90, 121, 123.25, 2, "")
    code = f"US.{symbol}261211C122000"
    bars, quotes = {}, {}
    for i in range(1, 3):
        t = at + i * MIN
        bars[t] = Bar(t, 122, 122.6, 121.8, 122.35, 100)
        price = final if i == 2 else 0.80
        quotes[t] = OptionQuote(
            code, price, price + 0.01, t + timedelta(seconds=7), symbol, EXP, 122, "CALL"
        )
    return portfolio.Ticket(
        symbol,
        sig,
        code,
        0.80,
        1.5,
        0,
        dict.fromkeys(portfolio.DEFAULT_WEIGHTS, 85),
        bars,
        quotes,
        opening=context(at, relation),
    )


def sample(*tickets):
    history, audit = {}, {}
    for t in tickets:
        at = t.signal.ts
        history.setdefault(at.date(), {}).setdefault(at, []).append(t)
        audit[str(at.date())] = dict(partial=False, opening_version=1)
    return history, audit


@pytest.mark.parametrize(
    "replacement",
    [
        None,
        [],
        "bad",
        dict(asof=TS.isoformat()),  # 10:17 is not a completed five-minute boundary.
        context(TS + 5 * MIN),
        context(TS - 5 * MIN),
        context(TS - timedelta(days=1)),
        context(TS.replace(tzinfo=None)),
        dict(context(), asof="fake"),
        dict(context(), relation=[]),
        dict(context(), mode="other"),
    ],
)
def test_bad_or_future_opening_context_never_defaults_to_neutral(replacement):
    assert report.decode_opening(replacement, "SPY", TS) is None


def test_clock_and_universe():
    assert report.decode_opening(context(), "QQQ", TS.astimezone(UTC)) == context()
    assert report.decode_opening(context(), "NVDA", TS) is None
    for hour, minute, accepted in [(9, 50, False), (9, 51, True), (11, 30, True), (11, 31, False)]:
        at = TS.replace(hour=hour, minute=minute)
        assert bool(report.decode_opening(context(at), "GLD", at)) == accepted


def test_journal_reads_only_matching_context_without_repairing_legacy_data(tmp_path):
    t = ticket()
    minutes = [
        Bar(TS + i * MIN, 120 + i * 0.04, 120.5 + i * 0.04, 119 + i * 0.04, 120.4 + i * 0.04, 120)
        for i in range(-35, 0)
    ] + [Bar(TS, 120.4, 122, 120.4, 121.9, 340)]
    at = TS + timedelta(seconds=7)
    book = replace(
        t.quotes[TS + MIN],
        bid=0.79,
        ask=0.80,
        timestamp=at,
        received_at=at,
        delta=0.45,
        theta=-0.07,
        volume=10000,
        bid_size=90,
        ask_size=90,
    )
    log = FlowJournal(tmp_path, opening_enabled=True)
    for i in range(-26, 89):
        dt = TS + i * MIN
        log.bars(dt, dict.fromkeys(ETFS, [Bar(dt, 122, 122.6, 121.8, 122.35, 100)]))
    log.candidate(
        at,
        TREND,
        "SPY",
        t.signal,
        2.8,
        premium_targets(),
        dict.fromkeys(ETFS, minutes),
        [book],
        opening=context(),
    )
    for quote in t.quotes.values():
        log.sample(quote.timestamp, [quote.code], [quote])
    log._writer.shutdown()
    path = tmp_path / f"{TS.date()}.jsonl"
    entries = [json.loads(x) for x in path.read_text().splitlines()]
    # Recreate the third series that genuine journals contained before GLD retired.
    for row in entries:
        if row["kind"] == "bars":
            row["series"]["GLD"] = row["series"]["SPY"]
    candidate = next(x for x in entries if x["kind"] == "candidate")
    candidate["technical"] = 90
    path.write_text("".join(json.dumps(x) + "\n" for x in entries))
    data, audit = portfolio.read_day(path)
    assert data[TS][0].opening == context()
    assert audit["partial"] and not audit["opening_partial"]
    assert not audit["opening_missing_minutes"]
    out = tmp_path / "out"
    portfolio.daily(tmp_path, out, TS.replace(hour=17))
    saved = json.loads((out / f"{TS.date()}-开盘对照.json").read_text())
    result = saved["families"]["trend"]["today"]["base"]
    assert result["net"] == 26.09 and result["marked_drawdown"] > 0
    candidate.pop("opening")
    entries[50]["opening_version"] = 0
    path.write_text("".join(json.dumps(x) + "\n" for x in entries))
    data, audit = portfolio.read_day(path)
    assert data[TS][0].opening is None
    assert audit["opening_partial"] and audit["opening_missing_minutes"] == 1


def test_no_gold_required_after_retirement_and_no_change_to_past_coverage():
    for day, missing in [(16, 115), (17, 0)]:
        first = TS.replace(day=day, hour=9, minute=51)
        ticks = {first + i * MIN for i in range(115)}
        result = report.opening_coverage(first, {"SPY": ticks, "QQQ": ticks})
        assert result["opening_missing_minutes"] == missing


def test_replay_each_family_and_mode_before_cooldown_and_apply_w1_cost_gate(tmp_path):
    inadmissible = ticket("GLD", family="first")
    inadmissible.signal = replace(inadmissible.signal, stop=121.899)
    history, audit = sample(
        ticket(relation="conflict", final=0.77),
        ticket(at=TS + 3 * MIN, relation="range", final=0.81),
        ticket(at=TS + 6 * MIN, relation="neutral", final=0.83),
        ticket(at=TS + 9 * MIN, relation="aligned", final=0.90),
        ticket("NVDA", at=TS + 27 * MIN),
        ticket("QQQ", at=TS.replace(hour=14)),
        inadmissible,
        ticket("SPY", at=TS.replace(hour=9, minute=58), family="first"),
        ticket("GLD", at=TS + MIN, family="first"),
    )
    data = report.write_opening_report(history, audit, tmp_path)
    assert data["live_reference"] == "trend/base"
    result = data["families"]["trend"]["today"]
    assert list(result) == list(MODES)
    assert [r["n"] for r in result.values()] == [1, 1, 1, 1]
    assert [r["net"] for r in result.values()] == [-12.91, -0.91, 5.09, 26.09]
    assert result["base"]["fees"] == 3.91
    assert result["base"]["drawdown"] == 12.91
    assert data["families"]["first"]["today"]["base"]["n"] == 1
    assert data["families"]["first"]["today"]["base"]["net"] == 26.09
    data2 = report.write_opening_report(history, audit, tmp_path)
    assert data2 == data
    rows = list(csv.DictReader((tmp_path / "最新开盘对照.csv").read_text("utf-8-sig").splitlines()))
    assert len(rows) == 16
    assert not list(tmp_path.glob("*.tmp"))
    assert "排除逆向与震荡" in (tmp_path / "最新开盘对照.html").read_text()


@pytest.mark.parametrize("issue", ["missing", "context", "partial"])
def test_exclude_whole_unpaired_day_without_zero_filling(tmp_path, issue):
    yesterday = ticket(at=TS - timedelta(days=1), relation="neutral")
    current = ticket()
    history, audit = sample(yesterday, ticket(relation="conflict", at=TS - MIN), current)
    if issue == "missing":
        current.quotes.clear()
    elif issue == "context":
        current.opening = None
    else:
        audit[str(TS.date())]["opening_partial"] = True
    result = report.write_opening_report(history, audit, tmp_path)["families"]["trend"]
    assert result["valid_days"] == 1
    assert result["cumulative"]["base"]["net"] == 26.09
    assert result["cumulative"]["aligned"]["net"] is None
    assert all(r["net"] is r["drawdown"] is r["win_pct"] is None for r in result["today"].values())
    if issue == "missing":
        assert result["today"]["aligned"]["missing"] == 1
        assert result["today"]["base"]["n"] == 1


def test_no_candidates_and_legacy_days(tmp_path):
    history = {TS.date(): {}}
    data = {str(TS.date()): dict(partial=False)}
    assert report.write_opening_report(history, data, tmp_path) is None
    data[str(TS.date())]["opening_version"] = 1
    result = report.write_opening_report(history, data, tmp_path)
    for family in result["families"].values():
        assert family["valid_days"] == 0
        assert family["today"]["guard"]["status"] == "无合格期权候选"
        assert family["cumulative"]["base"]["net"] is None


def test_daily_isolated_from_opening_failure(monkeypatch, tmp_path):
    (tmp_path / f"{TS.date()}.jsonl").touch()
    history, audit = sample(ticket())
    monkeypatch.setattr(
        portfolio, "read_day", lambda _: (history[TS.date()], audit[str(TS.date())])
    )

    def fail(*args):
        raise OSError("not writable")

    monkeypatch.setattr(report, "write_opening_report", fail)
    out = tmp_path / "out"
    data = portfolio.daily(tmp_path, out, TS.replace(hour=17))
    assert data["forward"]["net"] == 26.09
    assert (out / "最新持仓对照.csv").exists()
