"""One virtual account for both FLOW families. Offline. No order or Discord client."""

from __future__ import annotations

import csv
import json
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import ROUND_CEILING, Decimal

from app.integrations.flow_quotes import (
    OptionQuote,
    _budget_book_ok,
    commission,
    entry_rank,
)
from app.services.flow import _book_ok, _due, _observe
from app.services.flow_composite import DEFAULT_WEIGHTS, score_composite
from app.services.flow_plan import PremiumTargets, premium_targets, start_plan
from app.services.flow_strategy import Bar, Signal, _close
from app.services.flow_weighted import (
    MIN_BREAKOUT_VOLUME,
)
from app.services.trading_calendar import ET

MIN = timedelta(minutes=1)
SMALL = PremiumTargets(Decimal(50), Decimal(100), Decimal(1000))
REGULAR = premium_targets(Decimal(1000))
PROFILES = {
    "composite": DEFAULT_WEIGHTS,
    "technical": dict(zip(DEFAULT_WEIGHTS, (100, 0, 0, 0, 0, 0), strict=True)),
    "momentum": dict(zip(DEFAULT_WEIGHTS, (30, 25, 15, 10, 15, 5), strict=True)),
    "liquidity": dict(zip(DEFAULT_WEIGHTS, (30, 15, 25, 10, 15, 5), strict=True)),
    "market": dict(zip(DEFAULT_WEIGHTS, (30, 15, 15, 10, 15, 15), strict=True)),
}


@dataclass
class Ticket:
    symbol: str
    signal: Signal
    code: str
    price: float
    rvol: float
    rank: float
    components: dict
    bars: dict[datetime, Bar]
    # Quotes are keyed by the underlying decision minute, never the previous minute.
    quotes: dict[datetime, OptionQuote]
    book: OptionQuote | None = None

    def score(self, profile):
        weights = PROFILES[profile]
        usable = {k: v for k, v in self.components.items() if v is not None}
        coverage = sum(weights[k] for k in usable)
        if not coverage:
            return 0, 0
        return sum(weights[k] * v for k, v in usable.items()) / coverage, coverage


def money(x):
    return round(float(x), 2)


def cashflow(trade):
    p = trade["plan"]
    buys = [(p["qty"], trade["entry"])]
    sells = [(p["remaining"] + p["exit_qty"], trade["exit"])]
    for e in p["events"]:
        if e["qty"]:
            (buys if e["action"] == "ADD" else sells).append((e["qty"], e["price"]))
    assert sum(n for n, _ in buys) == sum(n for n, _ in sells)
    fees = sum(commission(n) for n, _ in buys + sells)
    cost, proceeds = [sum(n * 100 * Decimal(str(px)) for n, px in rows) for rows in (buys, sells)]
    gross = proceeds - cost
    net = gross - fees
    return {
        k: float(v)
        for k, v in dict(
            gross=gross,
            commission=fees,
            net=net,
            half=net - (cost + proceeds) * Decimal("0.005"),
            stress=net - (cost + proceeds) * Decimal("0.01"),
        ).items()
    }


def commission_breakdown(state):
    # Moomoo Canada: minimum per order; include the listed SEC fee on each sale.
    out = cashflow(state)
    p = state["plan"]
    sells = [(e["qty"], e["price"]) for e in p["events"] if e["action"] != "ADD" and e["qty"]]
    sells.append((p["remaining"] + p["exit_qty"], state["exit"]))
    sec = sum(
        (Decimal(q * 100) * Decimal(str(price)) * Decimal("0.0000206")).quantize(
            Decimal(".01"), rounding=ROUND_CEILING
        )
        for q, price in sells
        if q
    )
    out["sec"] = float(sec)
    out["fees"] = money(out["commission"] + float(sec))
    for k in ("net", "half", "stress"):
        out[k] = money(out[k] - float(sec))
    return out


def simulate(t, *, regular=False, strict=True, cash=1000.0, delay=0):
    s = t.signal
    targets = REGULAR if regular else SMALL
    plan = start_plan(t.price, targets=targets, policy="risk30")
    if not regular:
        plan.update(allow_add=False, can_add=False, add_limit=0)
    else:
        plan["add_limit"] = max(0, min(plan["add_limit"], cash - plan["spent"] - 5))
    state = dict(
        entry=t.price, entry_at=s.ts.isoformat(), signal={"direction": s.direction}, plan=plan
    )
    close = _close(s.ts.date())
    gaps = 0
    lag = 0
    for n in range(1, s.max_minutes + 1):
        at = s.ts + n * MIN
        bar = t.bars.get(at)
        if bar is None:
            break
        _due(state, s, [bar], at, close, True, None)
        quote = t.quotes.get(at)
        if not quote:
            gaps += 1
            if strict:
                break
            if "reason" not in state:
                continue
            # Sensitivity only: a liquidation instructed at this instant waits
            # for the first subsequent observed print. Never move the trigger.
            for lag in range(1, delay + 1):
                late = at + lag * MIN
                if late >= close:
                    break
                if late in t.quotes:
                    quote = t.quotes[late]
                    at = late
                    break
            if not quote:
                break
        if (
            quote.code != t.code
            or quote.timestamp.replace(second=0, microsecond=0) != at
            or (quote.bid_size is not None and quote.bid_size < plan["remaining"])
        ):
            break
        side = 1 if s.direction == "CALL" else -1
        confirmed = at + timedelta(seconds=30) < min(
            close - 2 * MIN, s.ts + s.max_minutes * MIN
        ) - 3 * MIN and side * (bar.close - s.reference) >= 0.25 * abs(s.reference - s.stop)
        _observe(state, state, quote, confirmed, True)
        if "exit" in state:
            break
    bought = [plan["qty"]] + [e["qty"] for e in plan["events"] if e["action"] == "ADD"]
    buy_fees = float(sum(commission(n) for n in bought))
    row = dict(
        buy_fees=buy_fees,
        ts=s.ts.isoformat(),
        symbol=t.symbol,
        side=s.direction,
        code=t.code,
        entry=t.price,
        quantity=plan["qty"],
        spent=plan["spent"],
        premium=money(plan["qty"] * t.price),
        added=plan["added_qty"],
        gaps=gaps,
        delay_min=lag,
    )
    if "exit" not in state:
        return dict(row, reason="MISSING")
    return dict(
        row,
        reason=state["reason"],
        exit_at=state["exit_at"],
        last=state["exit"],
        **commission_breakdown(state),
    )


def choose(group, profile, cash, regular=False, threshold=65):
    """Only entry-time inputs participate. Do not substitute after observing an exit gap."""
    shortlist = {}
    for t in group:
        score, coverage = t.score(profile)
        if score < threshold:
            continue
        try:
            plan = start_plan(t.price, targets=REGULAR if regular else SMALL, policy="risk30")
        except ValueError:
            continue
        if plan["spent"] + float(commission(plan["qty"])) > cash:
            continue
        # One contract per signal candidate, then one winner across the two families.
        key = (-score, -coverage, -t.rvol, t.rank, t.symbol, t.code)
        old = shortlist.get(t.symbol)
        if old is None or key < old[0]:
            shortlist[t.symbol] = (key, t)
    if not shortlist:
        return None
    key, selected = min(shortlist.values(), key=lambda pair: pair[0])
    return selected, len(shortlist)


def account(pool, profile="composite", *, regular=False, strict=True, threshold=65, delay=0):
    """Reserve cash for each entry. No reuse of sales within the session."""
    equity = 1000.0
    reserve = 0.0
    rows = []
    for day in sorted(pool):
        ranking = profile[day] if isinstance(profile, dict) else profile
        cash = equity - reserve
        count = streak = 0
        losses = Counter()
        sides = Counter()
        cool = {}
        daily = 0
        busy = None
        for at, batch in sorted(pool[day].items()):
            if count >= 3 or streak >= 2 or daily <= -50:
                break
            if busy and at <= busy:
                continue
            eligible = [
                t
                for t in batch
                if losses[t.symbol] < 2
                and sides[t.symbol, t.signal.direction] < 2
                and (t.symbol not in cool or at >= cool[t.symbol])
            ]
            result = choose(eligible, ranking, cash, regular, threshold)
            if result is None:
                continue
            t, competing = result
            score, coverage = t.score(ranking)
            row = simulate(t, regular=regular, strict=strict, cash=cash, delay=delay)
            row.update(
                profile=ranking,
                score=round(score, 2),
                coverage=coverage,
                family=t.signal.strategy,
                competing=competing,
                **t.components,
            )
            rows.append(row)
            if "net" not in row:
                # No assumed exit or replacement. Keep unresolved costs out of future cash.
                reserve += row["spent"] + row["buy_fees"]
                break
            count += 1
            busy = datetime.fromisoformat(row["exit_at"])
            cool[t.symbol] = busy + 15 * MIN
            daily = money(daily + row["net"])
            equity = money(equity + row["net"])
            row["priced_balance"] = equity
            cash = money(cash - row["spent"] - row["buy_fees"])
            streak = streak + 1 if row["net"] < 0 else 0
            losses[t.symbol] += int(row["net"] < 0)
            sides[t.symbol, t.signal.direction] += 1
    return rows


def stats(rows):
    priced = [x for x in rows if "net" in x]
    peak = balance = 1000.0
    worst = 0.0
    for row in priced:
        balance += row["net"]
        peak = max(peak, balance)
        worst = max(worst, peak - balance)
    n = len(priced)
    wins = sum(x["net"] > 0 for x in priced)
    return dict(
        attempts=len(rows),
        n=n,
        missing=len(rows) - n,
        days=len({x["ts"][:10] for x in priced}),
        competitions=sum(x["competing"] > 1 for x in rows),
        wins=wins,
        win_pct=money(wins * 100 / n) if n else None,
        **{
            k: money(sum(x[k] for x in priced))
            for k in ("gross", "commission", "sec", "fees", "net", "half", "stress")
        },
        drawdown=money(worst),
        priced_balance=money(balance),
        unresolved=money(sum(x["spent"] for x in rows if "net" not in x)),
    )


def write_csv(path, rows):
    if not rows:
        path.write_text("", encoding="utf-8")
        return
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(dict.fromkeys(k for r in rows for k in r)))
        w.writeheader()
        w.writerows(rows)


def timestamp(raw):
    value = datetime.fromisoformat(raw)
    if value.tzinfo is None:
        raise ValueError("Missing timezone")
    return value.astimezone(ET)


def decode_book(data):
    return OptionQuote(
        **{
            **data,
            "expiry": date.fromisoformat(data["expiry"]),
            "timestamp": timestamp(data["timestamp"]),
            "received_at": timestamp(data["received_at"]) if data.get("received_at") else None,
        }
    )


def decode_bars(records):
    return [Bar(**{**b, "ts": timestamp(b["ts"])}) for b in records]


def read_day(path):
    """Reconstruct the actual candidate universe from append-only public-market observations."""
    day = date.fromisoformat(path.stem)
    bars = defaultdict(dict)
    books = defaultdict(dict)
    pool = defaultdict(list)
    audit = Counter()
    seen = set()
    first, last = None, None
    for line in path.read_text(encoding="utf-8").splitlines():
        raw = json.loads(line)
        at = timestamp(raw["at"])
        if at.date() != day or raw["version"] != 1:
            raise ValueError("Wrong journal session or version")
        if raw["kind"] == "bars":
            first = min(first, at) if first else at
            last = max(last, at) if last else at
            for sym, series in raw["series"].items():
                for bar in decode_bars(series):
                    if bar.ts <= at and bar.ts.date() == day:
                        bars[sym].setdefault(bar.ts, bar)
            continue
        if raw["kind"] in ("held", "sample"):
            for data in raw["books"]:
                q = decode_book(data)
                m = at.replace(second=0, microsecond=0)
                received = q.received_at or at
                if (
                    m <= q.timestamp <= received < m + MIN
                    and 0 < q.bid <= q.ask
                    and max(at, received) - q.timestamp <= timedelta(seconds=15)
                ):
                    books[q.code].setdefault(m, q)
            continue
        if raw["kind"] != "candidate" or raw["rvol"] < MIN_BREAKOUT_VOLUME:
            continue
        sig = Signal(**{**raw["signal"], "ts": timestamp(raw["signal"]["ts"])})
        sym = raw["symbol"]
        if at.replace(second=0, microsecond=0) != sig.ts or raw["technical"] < 65:
            continue
        audit["signals"] += 1
        series = decode_bars(raw["bars"])
        context = {name: decode_bars(values) for name, values in raw["context"].items()}
        for obj in raw["books"]:
            q = decode_book(obj)
            if not 0.5 <= q.ask <= 1 or not _budget_book_ok(q.code, q, at):
                continue
            if not _book_ok(q, sym, sig, at, _close(day), budgeted=True):
                continue
            key = (sig.ts, sym, q.code)
            if key in seen:
                continue
            seen.add(key)
            rank = entry_rank(
                sig.reference, q.strike, q.ask, SMALL.entry, SMALL.entry_limit, book=q, signal=sig
            )
            if rank is None:
                continue
            score = score_composite(
                sig,
                series,
                technical=raw["technical"],
                symbol=sym,
                market=context,
                quote=q,
                as_of=max(at, q.received_at or at),
            )
            # Do not let missing option quality information inflate forward scores.
            if any(x in score.missing for x in ("momentum", "liquidity", "greeks", "reward_risk")):
                audit["incomplete_quality"] += 1
                continue
            audit["contracts"] += 1
            pool[sig.ts].append(
                Ticket(
                    sym,
                    sig,
                    q.code,
                    q.ask,
                    raw["rvol"],
                    rank,
                    score.components,
                    bars[sym],
                    books[q.code],
                    q,
                )
            )
    audit["bars"] = sum(len(values) for values in bars.values())
    if not audit["bars"]:
        raise ValueError("Missing underlying observations")
    audit["first_poll"] = first.strftime("%H:%M")
    audit["last_poll"] = last.strftime("%H:%M")
    audit["partial"] = first.hour * 60 + first.minute > 600 or last < _close(day) - timedelta(
        minutes=5
    )
    return pool, dict(audit)


def select_profile(history):
    """No production promotion. Fit on the earlier window, validate on later dates."""
    days = sorted(history)[-60:]
    if len(days) < 15:
        return "composite", "观察期未满 15 个有记录的交易日"
    n = max(5, len(days) // 3)
    earlier = {d: history[d] for d in days[:-n]}
    later = {d: history[d] for d in days[-n:]}
    variants = ("composite", "momentum", "liquidity", "market")
    train = {name: stats(account(earlier, name)) for name in variants}
    if train["composite"]["n"] < 30:
        return "composite", "训练段不足 30 笔"
    eligible = [
        key for key, s in train.items() if s["missing"] == 0 and s["n"] >= 30 and s["stress"] > 0
    ]
    if not eligible:
        return "composite", "没有通过训练段费用压力测试的完整方案"
    best = max(eligible, key=lambda key: train[key]["stress"] - train[key]["drawdown"])
    if best == "composite":
        return best, "原权重在训练段领先"
    current = stats(account(later))
    trial = stats(account(later, best))
    if (
        min(current["n"], trial["n"]) >= 10
        and not current["missing"]
        and not trial["missing"]
        and trial["stress"] > max(current["stress"], 0)
        and trial["net"] > current["net"]
        and trial["drawdown"] <= current["drawdown"]
    ):
        return best, "通过时间留出检查，仅用于下一期黑盒"
    return "composite", "留出段不足 10 笔或未改善收益与回撤"


def daily(journal, output, now):
    from app.services.trading_calendar import TradingCalendarService

    calendar = TradingCalendarService()
    days = sorted(journal.glob("????-??-??.jsonl"))
    if not days:
        raise ValueError("No live journals. Check installed FLOW collector.")
    history = {}
    audit = {}
    for path in days:
        day = date.fromisoformat(path.stem)
        if not calendar.is_trading_day(day) or now < calendar.session_close(day):
            continue
        history[day], audit[str(day)] = read_day(path)
    if not history:
        return None
    last = max(history)
    # The day being evaluated cannot influence its own choice.
    full = {d: p for d, p in history.items() if not audit[str(d)]["partial"]}
    prior = {d: p for d, p in full.items() if d < last}
    current, _ = select_profile(prior)
    future, reason = select_profile(full)
    output.mkdir(exist_ok=True, parents=True)
    report = dict(
        session=str(last),
        applied=current,
        following=future,
        reason=reason,
        data=audit[str(last)],
        sessions=len(history),
        training_sessions=len(full),
        weights=PROFILES[future],
        session_results={p: stats(account({last: history[last]}, p)) for p in PROFILES},
        cumulative={p: stats(account(history, p)) for p in PROFILES},
    )
    # Reproduce the sequence of walk-forward decisions, not the latest champion in hindsight.
    ranking = {}
    for d in sorted(history):
        p, _ = select_profile({k: h for k, h in full.items() if k < d})
        ranking[d] = p
    # Daily settlement with a shared balance across all forward dates.
    forward = account(history, ranking)
    report["forward"] = stats(forward)
    write_csv(output / f"{last}-trades.csv", forward)
    dest = output / f"{last}.json"
    temp = dest.with_suffix(".tmp")
    temp.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(dest)
    if (
        calendar.is_trading_day(now.date())
        and calendar.session_close(now.date()) <= now
        and last != now.date()
    ):
        raise ValueError("No journal for the latest completed session")
    return report
