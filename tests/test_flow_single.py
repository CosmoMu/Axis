"""End-to-end checks for the isolated, portfolio-wide shadow."""

import json
from dataclasses import replace
from datetime import date, datetime, timedelta

import pytest

from app.integrations.flow_quotes import OptionQuote
from app.services import flow_portfolio as p
from app.services.flow_journal import FlowJournal
from app.services.flow_plan import premium_targets
from app.services.flow_slots import entry_size
from app.services.flow_strategy import Bar, Signal
from app.services.flow_universe import session_symbols
from app.services.flow_weighted import TREND
from app.services.trading_calendar import ET

TS = datetime(2026, 12, 10, 10, 15, tzinfo=ET)
EXP = date(2026, 12, 11)


def example(sym="NVDA", *, at=TS, price=0.8, final=0.9, strength=85, minutes=2, family="trend"):
    s = Signal(family, at, "CALL", 121.9, 121, 123.25, minutes, "")
    code = f"US.{sym}261211C122000"
    bars = {}
    quotes = {}
    for j in range(1, minutes + 1):
        tick = at + j * p.MIN
        bars[tick] = Bar(tick, 122, 122.6, 121.8, 122.35, 120)
        value = final if j == minutes else price
        quotes[tick] = OptionQuote(
            code, value, value + 0.01, tick + timedelta(seconds=7), sym, EXP, 122, "CALL"
        )
    return p.Ticket(
        sym, s, code, price, 1.5, 0, dict.fromkeys(p.DEFAULT_WEIGHTS, strength), bars, quotes
    )


def pool(*tickets):
    data = {}
    for ticket in tickets:
        at = ticket.signal.ts
        data.setdefault(at.date(), {}).setdefault(at, []).append(ticket)
    return data


def test_rank_before_returns_one_slot_even_across_strategies():
    winner = example(family="first", final=0.64)
    later = example("AMD", at=TS + p.MIN, strength=100)
    loser = example("QQQ", strength=70, final=2)
    over = example("SPY", price=3.01, strength=99)
    for first, second in [(winner, loser), (loser, winner)]:
        rows = p.account(pool(first, second, later, over, winner))
        assert len(rows) == 1 and rows[0]["symbol"] == "NVDA"
        assert rows[0]["net"] == -51.91 and rows[0]["competing"] == 2
        assert rows[0]["quantity"] == 3 and rows[0]["added"] == 0


def test_no_rescue_on_quote_gap_and_no_cross_day_freeze():
    broken = example()
    broken.quotes.clear()
    other = example("AMD", strength=80, at=TS + 4 * p.MIN)
    tomorrow = example("SPY", at=TS + timedelta(days=1))
    rows = p.account(pool(broken, example("AAPL", strength=70), other, tomorrow))
    assert [r["symbol"] for r in rows] == ["NVDA", "SPY"]
    assert rows[0]["reason"] == "MISSING" and "net" not in rows[0]
    assert p.stats(rows)["unresolved"] == 240 and p.stats(rows)["n"] == 1


def test_gap_sensitivity_never_substitutes_an_exit():
    t = example()
    del t.quotes[TS + p.MIN]
    assert p.simulate(t)["reason"] == "MISSING"
    assert p.simulate(t, strict=False)["net"] == 7.99
    t.quotes.clear()
    assert "net" not in p.simulate(t, strict=False)


@pytest.mark.parametrize(
    "returns,size", [([0.75, 0.75, 1, 1], 2), ([0.90, 0.95, 0.97, 1], 3), ([0.29, 0.90, 0.90], 1)]
)
def test_daily_limits_use_realized_net_not_per_symbol(returns, size):
    tickets = [
        example(sym, at=TS + 4 * i * p.MIN, final=f)
        for i, (sym, f) in enumerate(zip(("NVDA", "QQQ", "TSLA", "AMD"), returns, strict=False))
    ]
    assert len(p.account(pool(*tickets))) == size


def test_same_underlying_cooldown_and_net_charges():
    rows = p.account(pool(example(), example(at=TS + 6 * p.MIN), example(at=TS + 18 * p.MIN)))
    assert len(rows) == 2
    assert p.stats(rows)["commission"] == 7.8 and p.stats(rows)["sec"] == 0.02
    assert p.stats(rows)["priced_balance"] == 1052.18
    assert p.stats(rows)["stress"] == 41.98
    assert entry_size(example(), cash=80) == 0


def test_momentum_add_disabled_and_initial_floor_applies():
    t = example(final=0.55, minutes=7)
    minute = TS + p.MIN
    t.quotes[minute] = replace(t.quotes[minute], bid=0.88, ask=0.89)
    t.quotes[TS + 2 * p.MIN] = replace(t.quotes[TS + 2 * p.MIN], bid=0.55, ask=0.56)
    row = p.simulate(t)
    assert row["added"] == 0 and row["reason"] == "TRAIL_SL"
    assert row["net"] == -27.01
    assert p.simulate(example(final=0.56))["reason"] == "TIME"
    initial = example(minutes=5)
    initial.quotes[minute] = replace(initial.quotes[minute], bid=0.56, ask=0.57)
    assert p.simulate(initial)["reason"] == "PREMIUM_SL"


def test_lock_preserves_equity_across_profiles_and_sessions():
    dates = [TS, TS + timedelta(days=1)]
    data = pool(*(example(at=d) for d in dates))
    assert (
        p.account(data, {dates[0].date(): "technical", dates[1].date(): "market"})[-1][
            "priced_balance"
        ]
        == 1052.18
    )
    assert p.select_profile(data)[0] == "composite"


@pytest.mark.parametrize("symbol", ["NVDA", "PLTR"])
def test_daily_uses_observed_book_and_stays_idempotent(tmp_path, capsys, symbol):
    t = example(symbol)
    bars = [
        Bar(TS + i * p.MIN, 120 + i * 0.04, 120.5 + i * 0.04, 119 + i * 0.04, 120.4 + i * 0.04, 120)
        for i in range(-35, 0)
    ]
    bars.append(Bar(TS, 120.4, 122, 120.4, 121.9, 340))
    log = FlowJournal(tmp_path)
    current = TS + timedelta(seconds=7)
    entry = replace(
        t.quotes[TS + p.MIN],
        bid=0.79,
        ask=0.80,
        timestamp=current,
        received_at=current,
        delta=0.45,
        theta=-0.07,
        volume=10000,
        bid_size=90,
        ask_size=90,
    )
    batch = {key: bars for key in [symbol, "QQQ", "SPY"]}
    # The daily ranked ticker need not be part of the universe when reading the report.
    with session_symbols([symbol]):
        log.bars(current, batch)
        log.candidate(current, TREND, symbol, t.signal, 2.8, premium_targets(), batch, [entry])
        for minute, q in t.quotes.items():
            log.bars(q.timestamp, {symbol: [t.bars[minute]]})
            log.sample(q.timestamp, [q.code], [q])
    log._writer.shutdown()
    file = tmp_path / f"{TS.date()}.jsonl"
    # Freeze the observed technical score for the test, independent of fixture prices.
    lines = [json.loads(x) for x in file.read_text().splitlines()]
    for item in lines:
        if item["kind"] == "candidate":
            item["technical"] = 90
    file.write_text("".join(json.dumps(item) + "\n" for item in lines))
    table, audit = p.read_day(file)
    assert audit["contracts"] == 1 and audit["partial"]
    assert symbol in audit["monitored_symbols"] and table[TS][0].symbol == symbol
    assert p.account({TS.date(): table})[0]["net"] == 26.09
    output = tmp_path / "report"
    for _ in range(2):
        p.daily(tmp_path, output, TS.replace(hour=17))
    report = json.loads((output / f"{TS.date()}.json").read_text())
    assert report["forward"]["n"] == 1 and report["forward"]["net"] == 26.09
    assert report["training_sessions"] == 0 and report["following"] == "composite"
    assert {path.name for path in output.iterdir()} == {
        f"{TS.date()}.json",
        f"{TS.date()}-trades.csv",
        f"{TS.date()}-持仓对照.csv",
        "最新持仓对照.csv",
        "最新持仓对照.html",
    }
    assert set(report["variants"]) == set(p.VARIANTS)
    assert report["limits"] == dict(start=1000, position=300, portfolio=500)
    assert (output / "最新持仓对照.csv").read_bytes() == (
        output / f"{TS.date()}-持仓对照.csv"
    ).read_bytes()
    for item in report["variants"].values():
        assert item["fixed"]["today"]["net_delta"] == 0
        assert item["forward"]["cumulative"]["net"] == 26.09
    # Old acquisition runs cannot cover the new budget. Never reserve against them.
    for item in lines:
        item.pop("watch_limit", None)
    file.write_text("".join(json.dumps(item) + "\n" for item in lines))
    legacy, audit = p.read_day(file)
    assert not legacy and audit["legacy_candidates"] == 1 and audit["partial"]
    capsys.readouterr()


def test_delayed_liquidation_takes_first_print_and_locks_slot():
    trade = example()
    last = trade.quotes.pop(TS + 2 * p.MIN)
    for i in (4, 5):
        at = TS + i * p.MIN
        trade.quotes[at] = replace(
            last, timestamp=at + timedelta(seconds=5), bid=0.59 if i == 4 else 1.5
        )
    assert "net" not in p.simulate(trade, strict=False)
    items = p.account(pool(trade, example("QQQ", at=TS + 3 * p.MIN)), strict=False, delay=5)
    assert len(items) == 1 and items[0]["delay_min"] == 2
    assert items[0]["net"] == -66.91


def test_no_add_with_explicit_quantity_even_with_momentum():
    t = example(price=0.5, minutes=8, final=0.8)
    for stamp, q in t.quotes.items():
        if stamp != TS + 8 * p.MIN:
            t.quotes[stamp] = replace(q, bid=0.54, ask=0.55)
    row = p.simulate(t)
    assert row["spent"] == 50 and row["quantity"] == 1 and row["added"] == 0
    assert row["fees"] == 2.01


def test_history_selects_later_window_only_with_improvement(monkeypatch):
    dates = [TS.date() + timedelta(days=i) for i in range(15)]
    data = {d: {} for d in dates}

    def score(window, profile="composite", *, variant="single"):
        earlier = max(window) < dates[10]
        better = profile == "momentum" and (earlier or validated)
        return [
            {
                "ts": TS.isoformat(),
                "net": 2 if better else 1,
                "competing": 1,
                "stress": 1 if better else 0.5,
                "half": 1,
                "commission": 2,
                "sec": 0.01,
                "fees": 2.01,
                "gross": 3,
            }
            for _ in range(3 * len(window))
        ]

    monkeypatch.setattr(p, "account", score)
    validated = False
    assert p.select_profile(data)[0] == "composite"
    validated = True
    assert p.select_profile(data)[0] == "momentum"


@pytest.mark.asyncio
async def test_after_close_retries_local_failure_then_only_once(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from app.bot.cogs import flow

    calls = []

    def review(journal, output, now):
        calls.append(now)
        assert journal == tmp_path
        if len(calls) == 1:
            raise OSError("fixture")
        return {"session": str(now.date()), "following": "composite"}

    monkeypatch.setattr(flow, "review_portfolio", review)
    cog = flow.FlowCog(None, None, {}, SimpleNamespace(journal=SimpleNamespace(directory=tmp_path)))
    close = TS.replace(hour=16, minute=0)
    for n in (0, 1, 5, 12):
        await cog._after_close(close + n * p.MIN)
    assert calls == [close, close + 5 * p.MIN]
    assert cog._reviewed == close.date()


def test_daily_comparison_keeps_carry_separate_and_forward_causal(tmp_path, monkeypatch):
    # A choice trained on Thursday can only be used on Friday.
    days = [TS.date(), (TS + timedelta(days=1)).date()]
    for day in days:
        (tmp_path / f"{day}.jsonl").touch()
    calls = []

    def pick(prior, variant):
        calls.append((variant, tuple(prior)))
        return ("technical" if prior and variant == "dual" else "composite"), "ok"

    def read(path):
        day = date.fromisoformat(path.stem)
        at = TS + timedelta(days=days.index(day))
        batch = [example(at=at, final=0.9), example("AMD", at=at, strength=70, final=0.75)]
        return pool(*batch)[day], dict(partial=day == days[-1])

    monkeypatch.setattr(p, "select_profile", pick)
    monkeypatch.setattr(p, "read_day", read)
    output = tmp_path / "out"
    first = p.daily(tmp_path, output, TS.replace(hour=17))
    assert first["variants"]["dual"]["applied"] == "composite"
    assert first["variants"]["dual"]["following"] == "technical"
    second = p.daily(tmp_path, output, TS.replace(hour=17) + timedelta(days=1))
    assert second["variants"]["single"]["applied"] == "composite"
    duo = second["variants"]["dual"]
    assert duo["applied"] == "technical"
    assert second["training_sessions"] == 1 and all(days[-1] not in c[1] for c in calls)
    assert duo["same_start"]["opening"] == 1000
    assert duo["fixed"]["today"]["opening"] == 1007.18
    assert duo["fixed"]["today"]["net_delta"] == -18.91
    assert duo["forward"]["cumulative"]["net_delta"] == -37.82
    assert duo["fixed"]["cumulative"]["overlaps"] == 2
    assert second["variants"]["dual_score80"]["fixed"]["cumulative"]["overlaps"] == 0


def test_forward_combines_simultaneous_marked_losses_without_inventing_history():
    first, second = example(strength=95), example("QQQ")
    for t in (first, second):
        key = TS + p.MIN
        t.book = replace(t.quotes[key], timestamp=TS, bid=0.79, ask=0.80)
        t.quotes[key] = replace(t.quotes[key], bid=0.64, ask=0.65)
    rows = p.account(pool(first, second), variant="dual")
    assert len(rows) == 2
    info = p.stats(rows)
    assert info["drawdown"] == 0
    assert info["marked_drawdown"] == 103.82
    assert info["marked_drawdown_pct"] == 10.38
    assert info["net"] == 52.18
    second.book = None
    assert p.stats(p.account(pool(first, second), variant="dual"))["marked_drawdown"] is None
    second.quotes.clear()
    same = pool(first, second)
    table = p.compare({v: p.stats(p.account(same, variant=v)) for v in p.VARIANTS})
    assert not table["dual"]["comparable"]
    assert table["dual"]["marked_drawdown"] is None


@pytest.mark.parametrize("day,expected_symbols", [(10, 8), (17, 7), (18, 12)])
def test_late_bars_never_repair_a_missing_poll(tmp_path, day, expected_symbols):
    at = TS.replace(day=day, hour=9, minute=51)
    symbols = p.coverage_symbols(at.date())
    assert len(symbols) == expected_symbols
    file = tmp_path / f"{at.date()}.jsonl"
    close = at.replace(hour=16)
    periods = int((close - at) / p.MIN)
    data = []
    for i in range(periods):
        dt = at + i * p.MIN
        if i == 40:
            continue
        records = [dict(ts=dt.isoformat(), open=1, high=1, low=1, close=1, volume=1)]
        if i == 41:
            records.insert(0, dict(records[0], ts=(dt - p.MIN).isoformat()))
        data.append(
            json.dumps(
                dict(
                    version=1,
                    at=dt.isoformat(),
                    kind="bars",
                    watch_limit=300,
                    series=dict.fromkeys(symbols, records),
                )
            )
        )
    file.write_text("\n".join(data))
    _, audit = p.read_day(file)
    assert audit["partial"] and audit["missing_minutes"] == 1
    row = json.loads(data[40])
    row["at"] = (at + 40 * p.MIN).isoformat()
    data.insert(40, json.dumps(row))
    file.write_text("\n".join(data))
    _, audit = p.read_day(file)
    assert not audit["partial"] and not audit["missing_minutes"]


def test_mid_session_expansion_requires_observed_minutes_only_after_selection(tmp_path):
    at = TS.replace(day=17, hour=9, minute=51)
    path = tmp_path / f"{at.date()}.jsonl"
    baseline = p.coverage_symbols(at.date())
    selected = (*baseline, "GOOGL", "PLTR")
    rows = []
    while at <= at.replace(hour=15, minute=55):
        observed = baseline if at.hour < 11 else selected
        bar = dict(ts=at.isoformat(), open=1, high=1, low=1, close=1, volume=1)
        row = dict(version=1, at=bar["ts"], kind="bars", watch_limit=300)
        if at.hour >= 11:
            row["universe"] = selected
        rows.append(dict(row, series=dict.fromkeys(observed, [bar])))
        at += p.MIN
    path.write_text("\n".join(map(json.dumps, rows)))
    _, audit = p.read_day(path)
    assert not audit["partial"] and audit["monitored_symbols"] == sorted(selected)
    del rows[-10]["series"]["PLTR"]
    path.write_text("\n".join(map(json.dumps, rows)))
    _, audit = p.read_day(path)
    assert audit["partial"] and audit["missing_minutes"] == 1
