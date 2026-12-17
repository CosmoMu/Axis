"""Quote-only research portfolios. Both FLOW families compete for the same slots."""

from __future__ import annotations

import csv
import json
import logging
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal

from app.integrations.flow_quotes import (
    OptionQuote,
    _budget_book_ok,
    commission,
)
from app.services import flow_opening_report
from app.services.flow import _book_ok, _due, _observe
from app.services.flow_composite import DEFAULT_WEIGHTS, score_composite
from app.services.flow_plan import PremiumTargets, start_plan
from app.services.flow_report import html_report
from app.services.flow_slots import (
    MIN_SCORE,
    PORTFOLIO_CAP,
    POSITION_CAP,
    START_EQUITY,
    VARIANTS,
    slots_account,
)
from app.services.flow_strategy import Bar, Signal, _close
from app.services.flow_universe import coverage_symbols
from app.services.flow_weighted import (
    MIN_BREAKOUT_VOLUME,
)
from app.services.trading_calendar import ET

MIN = timedelta(minutes=1)
LABELS = {
    "single": "单持仓",
    "dual": "双持仓",
    "dual_score80": "双持仓 · 第二笔 ≥80 分",
    "dual_corr": "双持仓 · 相关性过滤",
}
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
    opening: dict | None = None

    def score(self, profile):
        weights = PROFILES[profile]
        usable = {k: v for k, v in self.components.items() if v is not None}
        coverage = sum(weights[k] for k in usable)
        if not coverage:
            return 0, 0
        return round(sum(weights[k] * v for k, v in usable.items()) / coverage, 10), coverage


def money(x):
    return float(Decimal(str(x)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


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


def simulate(t, *, quantity=1, strict=True, cash=START_EQUITY, delay=0):
    """Price the exact whole-contract entry. The two budget fields coincide to disable adds."""
    s = t.signal
    premium = Decimal(str(t.price)) * 100 * quantity
    if (
        not isinstance(quantity, int)
        or quantity < 1
        or not Decimal("0.50") <= Decimal(str(t.price))
        or premium > POSITION_CAP
        or premium + commission(quantity) > Decimal(str(cash))
    ):
        raise ValueError("Invalid research quantity or premium")
    targets = PremiumTargets(premium, premium, Decimal(START_EQUITY))
    plan = start_plan(t.price, targets=targets, policy="risk30")
    state = dict(
        entry=t.price, entry_at=s.ts.isoformat(), signal={"direction": s.direction}, plan=plan
    )
    close = _close(s.ts.date())
    # A complete forward book path supports minute-sampled liquidation equity,
    # including the cost of closing the remainder after any partial sales.
    marks = {}
    if t.book is not None:
        marks[s.ts.isoformat()] = commission_breakdown({**state, "exit": t.book.bid})["net"]
    gaps = 0
    lag = 0
    missing_at = s.ts + MIN
    for n in range(1, s.max_minutes + 1):
        at = s.ts + n * MIN
        missing_at = at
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
                missing_at = late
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
        _observe(state, state, quote, False, True)
        if marks:
            marks[at.isoformat()] = commission_breakdown({**state, "exit": quote.bid})["net"]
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
        premium=money(premium),
        added=plan["added_qty"],
        gaps=gaps,
        delay_min=lag,
        net_marks=marks,
    )
    if "exit" not in state:
        return dict(row, reason="MISSING", missing_at=missing_at.isoformat())
    return dict(
        row,
        reason=state["reason"],
        exit_at=state["exit_at"],
        last=state["exit"],
        **commission_breakdown(state),
    )


def account(pool, profile="composite", *, variant="single", strict=True, delay=0):
    return slots_account(pool, variant, profile, strict=strict, delay=delay)


def _drawdown(changes, opening):
    peak = balance = Decimal(str(opening))
    worst = pct = Decimal(0)
    for key in sorted(changes):
        balance += changes[key]
        peak = max(peak, balance)
        worst = max(worst, peak - balance)
        if peak > 0:
            pct = max(pct, 100 * (peak - balance) / peak)
    return money(worst), money(pct), money(balance)


def stats(rows, opening=START_EQUITY):
    """Keep completed-trade drawdown distinct from combined liquidation marks."""
    priced = [x for x in rows if "net" in x]
    settled = defaultdict(Decimal)
    for row in priced:
        settled[row.get("exit_at", row["ts"])] += Decimal(str(row["net"]))
    worst, pct, balance = _drawdown(settled, opening)
    marked = marked_pct = None
    if rows and all("net" in r and r.get("net_marks") and not r["gaps"] for r in rows):
        changes = defaultdict(Decimal)
        for row in rows:
            previous = Decimal(0)
            for at, value in sorted(row["net_marks"].items()):
                value = Decimal(str(value))
                changes[at] += value - previous
                previous = value
        marked, marked_pct, _ = _drawdown(changes, opening)
    n = len(priced)
    wins = sum(x["net"] > 0 for x in priced)
    return dict(
        attempts=len(rows),
        n=n,
        missing=len(rows) - n,
        return_pct=money(
            100 * (Decimal(str(balance)) - Decimal(str(opening))) / Decimal(str(opening))
        )
        if opening > 0
        else None,
        days=len({x["ts"][:10] for x in priced}),
        competitions=sum(x["competing"] > 1 for x in rows),
        overlaps=sum(x.get("slot") == 2 for x in rows),
        peak_premium=money(max((x.get("combined", 0) for x in rows), default=0)),
        wins=wins,
        win_pct=money(wins * 100 / n) if n else None,
        **{
            k: money(sum(x[k] for x in priced))
            for k in ("gross", "commission", "sec", "fees", "net", "half", "stress")
        },
        opening=money(opening),
        drawdown=worst,
        drawdown_pct=pct,
        marked_drawdown=marked,
        marked_drawdown_pct=marked_pct,
        gapped=sum(bool(x.get("gaps")) for x in rows),
        delayed=sum(bool(x.get("delay_min")) for x in priced),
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
    baseline = frozenset(coverage_symbols(day))
    symbols = baseline
    required_by_minute = {}
    bars = defaultdict(dict)
    books = defaultdict(dict)
    pool = defaultdict(list)
    audit = Counter()
    seen = set()
    first, last = None, None
    opening_start = None
    opening_ticks = defaultdict(set)
    for line in path.read_text(encoding="utf-8").splitlines():
        raw = json.loads(line)
        at = timestamp(raw["at"])
        if at.date() != day or raw["version"] != 1:
            raise ValueError("Wrong journal session or version")
        if raw["kind"] in ("bars", "candidate") and raw.get("watch_limit", 0) < POSITION_CAP:
            audit["legacy_polls"] += 1
        if raw["kind"] == "bars":
            # The live list may have changed since this journal was written. Keep
            # legacy requirements, and only require additions from activation on.
            if "universe" in raw:
                recorded = raw["universe"]
                if not isinstance(recorded, list) or not all(
                    isinstance(s, str) and s.isascii() and s.isalpha() and s.isupper()
                    for s in recorded
                ):
                    raise ValueError("Invalid recorded FLOW universe")
                symbols = baseline.union(s for s in recorded if s != "GLD")
            required_by_minute[at.replace(second=0, microsecond=0)] = symbols
            if opening_start is None and raw.get("opening_version") == 1:
                opening_start = at
            first = min(first, at) if first else at
            last = max(last, at) if last else at
            for sym, series in raw["series"].items():
                if sym not in symbols:
                    continue
                for bar in decode_bars(series):
                    if bar.ts.date() != day or bar.ts > at:
                        continue
                    # Only the first snapshot of the day may bootstrap past closes.
                    # A later backfill must not repair a previously missed poll.
                    if at == first or bar.ts == at.replace(second=0, microsecond=0):
                        bars[sym].setdefault(bar.ts, bar)
                        if raw.get("opening_version") == 1 and sym in flow_opening_report.ETFS:
                            opening_ticks[sym].add(bar.ts)
            continue
        if raw["kind"] in ("held", "sample", "candidate"):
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
        # Pre-upgrade candidates lacked the expanded follow-up universe. They
        # must not freeze the new portfolios with irrecoverable quote gaps.
        if raw["kind"] == "candidate" and raw.get("watch_limit", 0) < POSITION_CAP:
            audit["legacy_candidates"] += 1
            continue
        if raw["kind"] != "candidate" or raw["rvol"] < MIN_BREAKOUT_VOLUME:
            continue
        sig = Signal(**{**raw["signal"], "ts": timestamp(raw["signal"]["ts"])})
        sym = raw["symbol"]
        if sym not in symbols:
            continue
        if at.replace(second=0, microsecond=0) != sig.ts or raw["technical"] < MIN_SCORE:
            continue
        audit["signals"] += 1
        opening = flow_opening_report.decode_opening(raw.get("opening"), sym, sig.ts)
        series = decode_bars(raw["bars"])
        context = {name: decode_bars(values) for name, values in raw["context"].items()}
        for obj in raw["books"]:
            q = decode_book(obj)
            if not 0.5 <= q.ask <= POSITION_CAP / 100 or not _budget_book_ok(q.code, q, at):
                continue
            if not _book_ok(q, sym, sig, at, _close(day), budgeted=True):
                continue
            key = (sig.ts, sym, q.code, sig.strategy)
            if key in seen:
                continue
            seen.add(key)
            # Book depth and projected friction depend on actual size, including the second slot.
            rank = abs(q.strike - sig.reference) / sig.reference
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
                    opening,
                )
            )
    audit["bars"] = sum(len(values) for values in bars.values())
    if not audit["bars"]:
        raise ValueError("Missing underlying observations")
    audit["first_poll"] = first.strftime("%H:%M")
    audit["last_poll"] = last.strftime("%H:%M")
    # 09:51 is the first eligible trend minute. Exclude incomplete observations
    # from calibration even if both ends of the trading day are present.
    start = first.replace(hour=9, minute=51, second=0, microsecond=0)
    expected = int((_close(day) - 5 * MIN - start) / MIN)
    audit["monitored_symbols"] = sorted(baseline.union(*required_by_minute.values()))
    audit["missing_minutes"] = sum(
        any(minute not in bars[sym] for sym in required_by_minute.get(minute, baseline))
        for minute in (start + i * MIN for i in range(expected))
    )
    audit["partial"] = (
        bool(audit["missing_minutes"])
        or bool(audit["legacy_polls"])
        or first >= start + MIN
        or last < _close(day) - timedelta(minutes=5)
    )
    if opening_start:
        return pool, {**audit, **flow_opening_report.opening_coverage(opening_start, opening_ticks)}
    return pool, dict(audit)


def select_profile(history, variant="single"):
    """No production promotion. Fit on the earlier window, validate on later dates."""
    days = sorted(history)[-60:]
    if len(days) < 15:
        return "composite", "观察期未满 15 个有记录的交易日"
    n = max(5, len(days) // 3)
    earlier = {d: history[d] for d in days[:-n]}
    later = {d: history[d] for d in days[-n:]}
    variants = ("composite", "momentum", "liquidity", "market")
    train = {name: stats(account(earlier, name, variant=variant)) for name in variants}
    if train["composite"]["missing"]:
        return "composite", "基准训练段存在未定价记录"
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
    current = stats(account(later, variant=variant))
    trial = stats(account(later, best, variant=variant))
    if (
        min(current["n"], trial["n"]) >= 10
        and not current["missing"]
        and not trial["missing"]
        and trial["stress"] > max(current["stress"], 0)
        and trial["net"] > current["net"]
        and trial["drawdown"] <= current["drawdown"]
        and (
            current.get("marked_drawdown") is None
            or (
                trial.get("marked_drawdown") is not None
                and trial["marked_drawdown"] <= current["marked_drawdown"]
            )
        )
    ):
        return best, "通过时间留出检查，仅用于下一期黑盒"
    return "composite", "留出段不足 10 笔或未改善收益与回撤"


def compare(results):
    """Compare on the same horizon. Positive drawdown deltas mean higher risk."""
    base = results["single"]
    return {
        variant: dict(
            **info,
            net_delta=money(info["net"] - base["net"])
            if not (info["missing"] or base["missing"])
            else None,
            drawdown_delta=money(info["drawdown"] - base["drawdown"])
            if not (info["missing"] or base["missing"])
            else None,
            marked_delta=money(info["marked_drawdown"] - base["marked_drawdown"])
            if info["marked_drawdown"] is not None and base["marked_drawdown"] is not None
            else None,
            comparable=not (info["missing"] or base["missing"]),
        )
        for variant, info in results.items()
    }


def comparison_rows(results, period, method):
    for key, info in results.items():
        yield {
            "区间": period,
            "评分或取价": method,
            "持仓方案": LABELS[key],
            "数据": "已定价" if info["comparable"] else "缺报价，仅作小计",
            "已定价笔数": info["n"],
            "未定价笔数": info["missing"],
            "未定价权利金 USD": info["unresolved"],
            "出现报价缺口的笔数": info["gapped"],
            "延后离场笔数": info["delayed"],
            "第二笔开仓次数": info["overlaps"],
            "最高同时权利金 USD": info["peak_premium"],
            "期初 USD": info["opening"],
            "手续费 USD": info["fees"],
            "扣费净收益 USD": info["net"],
            "净收益率 %": info["return_pct"],
            "净收益比单持仓 USD": info["net_delta"] if info["comparable"] else "",
            "已平仓最大回撤 USD": info["drawdown"],
            "已平仓最大回撤 %": info["drawdown_pct"],
            "回撤比单持仓 USD": info["drawdown_delta"] if info["comparable"] else "",
            "含浮盈亏的分钟最大回撤 USD": info["marked_drawdown"],
            "含浮盈亏的分钟最大回撤 %": info["marked_drawdown_pct"],
            "分钟回撤比单持仓 USD": info["marked_delta"],
            "胜率 %": info["win_pct"],
            "双边各多 1% 成本后的净收益 USD": info["stress"],
            "期末已定价 USD": info["priced_balance"],
        }


def periods(trades, last):
    overall = compare({v: stats(rows) for v, rows in trades.items()})
    current = {}
    for v, rows in trades.items():
        todays = [row for row in rows if row["ts"][:10] == str(last)]
        opening = money(
            START_EQUITY
            + sum(row["net"] for row in rows if row["ts"][:10] < str(last) and "net" in row)
        )
        current[v] = stats(todays, opening)
    return compare(current), overall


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
    if (
        calendar.is_trading_day(now.date())
        and calendar.session_close(now.date()) <= now
        and last != now.date()
    ):
        raise ValueError("No journal for the latest completed session")
    full = {d: p for d, p in history.items() if not audit[str(d)]["partial"]}
    variants, fixed, forward = {}, {}, {}
    # Same weights isolate the effect of the slot rules. Optimized series are separate.
    for variant in VARIANTS:
        ranking = {
            d: select_profile({k: h for k, h in full.items() if k < d}, variant)[0] for d in history
        }
        future, reason = select_profile(full, variant)
        fixed[variant] = account(history, variant=variant)
        forward[variant] = account(history, ranking, variant=variant)
        variants[variant] = dict(
            applied=ranking[last],
            following=future,
            reason=reason,
            weights=PROFILES[future],
            profiles={p: stats(account(history, p, variant=variant)) for p in PROFILES},
        )
    output.mkdir(exist_ok=True, parents=True)
    table, ledger = [], []
    partial = sum(a["partial"] for a in audit.values())
    # An unpriced exit can tie up a rolling portfolio. Keep a separate same-start
    # daily comparison available without releasing the unresolved reserve.
    fresh = {v: account({last: history[last]}, variant=v) for v in VARIANTS}
    same_start = compare({v: stats(rows) for v, rows in fresh.items()})
    label = str(last) + ("（时段不完整）" if audit[str(last)]["partial"] else "")
    sections = [(f"{label} · 同日起点 $1,000", same_start)]
    table.extend(comparison_rows(same_start, label, "同日起点 $1,000"))
    for variant, rows in fresh.items():
        variants[variant]["same_start"] = same_start[variant]
        ledger.extend(dict(mode="same_start", **r) for r in rows)
    for series, mode, label in ((fixed, "fixed", "统一综合分"), (forward, "forward", "逐日选权重")):
        today, total = periods(series, last)
        for variant, rows in series.items():
            variants[variant][mode] = dict(today=today[variant], cumulative=total[variant])
            ledger.extend(dict(mode=mode, **r) for r in rows)
        for compared, period, incomplete in (
            (today, str(last), audit[str(last)]["partial"]),
            (total, "累计", partial),
        ):
            if incomplete:
                period += f"（含 {int(incomplete)} 个不完整交易日）"
            table.extend(comparison_rows(compared, period, label))
            sections.append((f"{period} · {label}", compared))
    single = variants["single"]
    report = dict(
        session=str(last),
        limits=dict(start=START_EQUITY, position=POSITION_CAP, portfolio=PORTFOLIO_CAP),
        variants=variants,
        data=audit[str(last)],
        sessions=len(history),
        training_sessions=len(full),
        partial_sessions=partial,
        **{k: single[k] for k in ("applied", "following", "reason", "weights")},
        forward=single["forward"]["cumulative"],
        cumulative=single["profiles"],
        session_results={p: stats(account({last: history[last]}, p)) for p in PROFILES},
    )
    for name, rows in (
        (f"{last}-trades.csv", ledger),
        (f"{last}-持仓对照.csv", table),
        ("最新持仓对照.csv", table),
    ):
        dest = output / name
        temp = dest.with_suffix(".tmp")
        write_csv(temp, rows)
        temp.replace(dest)
    dest = output / "最新持仓对照.html"
    temp = dest.with_suffix(".tmp")
    note = (
        f"单笔最多 ${POSITION_CAP}，同时持仓合计最多 ${PORTFOLIO_CAP}。"
        "同日起点独立测试，另外两组按日结转资金。"
        f"共 {len(history)} 天，{len(full)} 天可用于优化。"
        "先比较统一综合分，再检查逐日调整权重后的结果。"
    )
    temp.write_text(html_report(f"{last} · 每日持仓对照", note, sections), encoding="utf-8")
    temp.replace(dest)
    dest = output / f"{last}.json"
    temp = dest.with_suffix(".tmp")
    temp.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(dest)
    try:
        flow_opening_report.write_opening_report(history, audit, output)
    except Exception as exc:
        report["opening_retry"] = True
        logging.getLogger(__name__).warning(
            "event=flow_opening_report_failed error_type=%s", type(exc).__name__
        )
    return report
