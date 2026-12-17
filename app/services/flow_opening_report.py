"""Isolated morning ETF books from the opening observations frozen at decision time."""

from __future__ import annotations

import json
from datetime import datetime, time, timedelta
from html import escape

from app.services.flow_opening_rules import END, ETFS, LABELS, LIVE_MODE, MODES, allowed, cut_time
from app.services.flow_report import _STYLE
from app.services.flow_slots import POSITION_CAP, START_EQUITY
from app.services.flow_strategy import equity_cost_ok
from app.services.flow_universe import coverage_symbols
from app.services.flow_weighted import ACTIVE, TREND
from app.services.trading_calendar import ET

_START = time(9, 51)
_FAMILIES = {ACTIVE.family: "W1 首破", TREND.family: "区间突破动量"}
_METRICS = {
    "fees": "手续费 USD",
    "net": "扣费净收益 USD",
    "win_pct": "胜率 %",
    "drawdown": "已平仓最大回撤 USD",
    "marked_drawdown": "分钟最大回撤 USD",
    "stress": "双边各多 1% 成本后 USD",
}


def decode_opening(raw, symbol: str, at: datetime) -> dict | None:
    """Ignore untagged, stale or future records. Never reclassify from later bars."""
    if not isinstance(raw, dict) or symbol not in ETFS or at.tzinfo is None:
        return None
    local = at.astimezone(ET)
    if not _START <= local.time() <= END:
        return None
    if not all(isinstance(raw.get(key), str) for key in ("asof", "relation", "mode")):
        return None
    if raw["relation"] not in LABELS or raw["mode"] not in MODES:
        return None
    try:
        stamp = datetime.fromisoformat(raw["asof"])
        if stamp.tzinfo is None or stamp.astimezone(ET) != cut_time(local):
            return None
    except (OverflowError, ValueError):
        return None
    return {key: raw[key] for key in ("asof", "relation", "mode")}


def opening_coverage(start: datetime, ticks: dict[str, set[datetime]]) -> dict:
    """Require the session's ETFs through the last possible exit."""
    symbols = coverage_symbols(start.date(), opening=True)
    first = datetime.combine(start.date(), _START, tzinfo=ET)
    last = datetime.combine(start.date(), END, tzinfo=ET) + timedelta(minutes=15)
    minute = timedelta(minutes=1)
    missing = sum(
        any(first + i * minute not in ticks.get(symbol, ()) for symbol in symbols)
        for i in range((last - first) // minute + 1)
    )
    return dict(
        opening_version=1,
        opening_missing_minutes=missing,
        opening_partial=bool(missing or start >= first + minute),
    )


def _collect(day, batches, family):
    candidates, missing = {}, set()
    start = time(10, 1) if family == ACTIVE.family else _START
    for at, tickets in batches.items():
        if at.date() != day or not start <= at.time() <= END:
            continue
        for ticket in tickets:
            sig = ticket.signal
            if (
                ticket.symbol not in coverage_symbols(day, opening=True)
                or sig.strategy != family
                or sig.ts != at
            ):
                continue
            # W1 is journalled before the final ETF equity-cost check.
            if not equity_cost_ok(sig.reference, abs(sig.reference - sig.stop)):
                continue
            if decode_opening(ticket.opening, ticket.symbol, at) is None:
                missing.add((at, ticket.symbol))
                continue
            candidates.setdefault(at, []).append(ticket)
    return candidates, len(missing)


def _replay(day, candidates, mode):
    from app.services.flow_portfolio import account

    batches = {
        at: [t for t in tickets if allowed(mode, t.opening["relation"])]
        for at, tickets in candidates.items()
    }
    return account({day: batches}, variant="single", strict=True)


def _metrics(rows, issue=""):
    from app.services.flow_portfolio import stats

    info = stats(rows)
    valid = bool(info["n"] and not issue and not info["missing"])
    return {
        "status": issue or ("已定价" if valid else "无入场"),
        "n": info["n"],
        "missing": info["missing"],
        **{key: info[key] if valid else None for key in _METRICS},
    }


def _compare(history, audit, family):
    last = max(history)
    totals = {mode: [] for mode in MODES}
    checks = {}
    for day in sorted(history):
        observation = audit[str(day)]
        eligible, missing = _collect(day, history[day], family)
        issue = ""
        if not observation.get("opening_version") and not (eligible or missing):
            issue = "未采集开盘结构"
        elif observation.get("opening_partial", observation.get("partial", True)):
            issue = "早盘采集不完整"
        elif missing:
            issue = "缺少有效开盘结构"
        elif not eligible:
            issue = "无合格期权候选"
        results = {m: _replay(day, eligible, m) for m in MODES}
        if any("net" not in row for rows in results.values() for row in rows):
            issue = issue or "存在未定价记录"
        if not issue and not any(results.values()):
            issue = "无入场"
        # Pair all four arms by date. A filtered-out operation genuinely contributes
        # no trade. Never drop one arm's missing quote and keep another's gain.
        if not issue:
            for mode in MODES:
                totals[mode].extend(results[mode])
        checks[str(day)] = dict(
            included=not issue,
            status=issue or "完整",
            missing_context=missing,
            missing_minutes=observation.get("opening_missing_minutes"),
        )
        if day == last:
            today = {mode: _metrics(rows, issue) for mode, rows in results.items()}
    valid = sum(record["included"] for record in checks.values())
    return dict(
        valid_days=valid,
        audit=checks,
        today=today,
        cumulative={
            m: _metrics(rows, "" if valid else "无完整可比日") for m, rows in totals.items()
        },
    )


def _table(report):
    for period, caption in (("today", report["session"]), ("cumulative", "累计")):
        for family, title in _FAMILIES.items():
            comparison = report["families"][family]
            for mode, name in MODES.items():
                row = comparison[period][mode]
                live = family == TREND.family and mode == LIVE_MODE
                yield {
                    "期间": caption,
                    "策略": title,
                    "结构筛选": name,
                    "用途": "前台规则对照" if live else "黑盒",
                    "可比日": (
                        comparison["valid_days"]
                        if period == "cumulative"
                        else int(comparison["audit"][report["session"]]["included"])
                    ),
                    "数据": row["status"],
                    "已定价": row["n"],
                    "未定价": row["missing"],
                    **{label: row[key] for key, label in _METRICS.items()},
                }


def _html(report, rows):
    title = f"{report['session']} · 开盘结构对照"
    parts = [
        '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width,initial-scale=1">',
        f"<title>{title}</title><style>{_STYLE}</style></head><body><main>",
        f"<header><b>AXIS / FLOW</b><h1>{title}</h1><p>{escape(report['note'])}</p></header>",
    ]
    headers = (
        "筛选",
        "数据",
        "定价 / 缺价",
        "手续费 USD",
        "扣费净收益 USD",
        "胜率 %",
        "已平仓最大回撤 USD",
        "分钟最大回撤 USD",
    )
    for at in range(0, len(rows), len(MODES)):
        first = rows[at]
        parts.append(
            f"<h2>{first['期间']} · {first['策略']} · 可比 {first['可比日']} 日</h2>"
            "<table><thead><tr>"
            + "".join(f"<th>{k}</th>" for k in headers)
            + "</tr></thead><tbody>"
        )
        for row in rows[at : at + len(MODES)]:
            parts.append(f"<tr><th>{row['结构筛选']}<small>{row['用途']}</small></th>")
            parts.append(f'<td data-label="数据">{row["数据"]}</td>')
            parts.append(f'<td data-label="定价 / 缺价">{row["已定价"]} / {row["未定价"]}</td>')
            for key in headers[3:]:
                value = row[key]
                label = "—" if value is None else f"{value:,.2f}"
                parts.append(f'<td data-label="{key}">{label}</td>')
            parts.append("</tr>")
        parts.append("</tbody></table>")
    parts.append("</main></body></html>")
    return "".join(parts)


def write_opening_report(history, audit, output):
    """Run after the standard portfolio has committed. No production settings are modified."""
    from app.services.flow_portfolio import write_csv

    if not any(a.get("opening_version") for a in audit.values()) and not any(
        t.opening for batches in history.values() for group in batches.values() for t in group
    ):
        return None
    last = str(max(history))
    symbols = "、".join(coverage_symbols(max(history), opening=True))
    report = dict(
        session=last,
        live_reference=f"{TREND.family}/{LIVE_MODE}",
        note=(
            f"当日覆盖 {symbols}，09:51–11:30 ET。每日独立从 ${START_EQUITY:,} 起算，"
            f"单持仓限 ${POSITION_CAP}。按报价扣除估算费用，不代表实盘成交。"
            "各策略内部按相同完整日累计，任一筛选组缺价则整组当日不计。"
            "仅比较已采集的合格期权候选。无数据或无入场用横线表示。"
        ),
        families={family: _compare(history, audit, family) for family in _FAMILIES},
    )
    rows = list(_table(report))
    output.mkdir(exist_ok=True, parents=True)
    for filename, content in (
        (
            f"{last}-开盘对照.json",
            json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False),
        ),
        ("最新开盘对照.csv", None),
        ("最新开盘对照.html", _html(report, rows)),
    ):
        dest = output / filename
        tmp = dest.with_suffix(".tmp")
        if content is None:
            write_csv(tmp, rows)
        else:
            tmp.write_text(content, encoding="utf-8")
        tmp.replace(dest)
    return report
