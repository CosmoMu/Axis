"""Replay validated RTH candles, then separately audit the picked rule on option prints."""

from __future__ import annotations

import argparse
import csv
import json
import math
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.integrations.flow_quotes import contract_code  # noqa: E402
from app.services.flow_strategy import Bar, compare, replay  # noqa: E402
from app.services.flow_universe import ACTIVE_SYMBOLS  # noqa: E402
from app.services.trading_calendar import ET  # noqa: E402

DATA = ROOT / "var/flow"


def load(symbol: str) -> list[Bar]:
    with (DATA / f"{symbol}.csv").open() as f:
        return [
            Bar(datetime.fromisoformat(row[0]).astimezone(ET), *map(float, row[1:]))
            for row in list(csv.reader(f))[1:]
        ]


def get_prints(q, code, day):
    import moomoo as m

    file = DATA / f"{code}-{day}.json"
    if file.is_file():
        return json.loads(file.read_text())
    for i in range(3):
        ret, bars, more = q.request_history_kline(
            code,
            start=day,
            end=day,
            ktype=m.KLType.K_1M,
            autype=m.AuType.NONE,
            max_count=1000,
            session=m.Session.RTH,
        )
        if ret == 0:
            if more is not None:
                raise ValueError("Incomplete page")
            result = {
                r.time_key: float(r.open)
                for r in bars.itertuples()
                if r.code == code and r.volume > 0 and math.isfinite(r.open) and r.open > 0
            }
            file.write_text(json.dumps(result))
            return result
        if "未知股票" in str(bars):
            return {}
        print("Option query unavailable", code, "attempt", i + 1, flush=True)
        time.sleep(2 ** (i + 1))
    return {}


def print_result(t, bars):
    # Earliest trade in next minute after each decision. Never use exit bar's open.
    entry, exit_ = [
        bars.get((ts + timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S"))
        for ts in (t.entry_ts, t.exit_ts)
    ]
    if not entry or not exit_:
        return None
    return dict(
        entry=entry,
        exit=exit_,
        gross=round((exit_ - entry) * 100, 2),
        net=round((exit_ - entry) * 100 - 2 - 100 * 0.01 * (entry + exit_), 2),
        stress=round((exit_ - entry) * 100 - 2 - 100 * 0.02 * (entry + exit_), 2),
    )


def audit(data, report):
    import moomoo as m
    from dotenv import dotenv_values

    # Fixed recent window, no retries at different strikes. History quota is per code.
    dates = sorted(
        {b.ts.date().isoformat() for b in data["SPY"] if b.ts.date().isoformat() >= report["split"]}
    )[-10:]
    candidates = []
    for symbol, bars in data.items():
        for t in replay([b for b in bars if b.ts.date().isoformat() in dates], report["winner"]):
            code = contract_code(symbol, t.signal.direction, t.signal.reference, t.entry_ts.date())
            candidates.append((t, code))
    e = dotenv_values(ROOT / ".env")
    q = m.OpenQuoteContext(
        host=e.get("MOOMOO_OPEND_HOST") or "127.0.0.1",
        port=int(e.get("MOOMOO_OPEND_PORT") or 11111),
    )
    rows = []
    try:
        r, quota = q.get_history_kl_quota(get_detail=True)
        need = len({c for t, c in candidates})
        print("option candidates", len(candidates), "unique", need, flush=True)
        if r or quota[1] < need or need > 210:
            raise RuntimeError("Quota check failed")
        for t, code in sorted(candidates, key=lambda x: x[0].entry_ts):
            day = t.entry_ts.date().isoformat()
            bars = get_prints(q, code, day)
            result = print_result(t, bars)
            rows.append(
                dict(
                    code=code,
                    start=t.entry_ts.isoformat(),
                    end=t.exit_ts.isoformat(),
                    reason=t.reason,
                    result=result,
                )
            )
            time.sleep(0.15)
    finally:
        q.close()
    (DATA / "options.json").write_text(json.dumps(rows, indent=2))
    valid = [x["result"] for x in rows if x["result"] is not None]
    return dict(
        start=dates[0],
        end=dates[-1],
        candidates=len(rows),
        trades=len(valid),
        wins=sum(x["net"] > 0 for x in valid),
        **{
            k: round(sum(x[k] for x in valid), 2) if valid else None
            for k in ("gross", "net", "stress")
        },
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--options", action="store_true")
    args = parser.parse_args()
    data = {s: load(s) for s in ACTIVE_SYMBOLS}
    report = compare(data)
    if min(report["complete_by_symbol"].values()) != report["sessions"]:
        raise ValueError("Incomplete underlying coverage")
    if report["winner"]:
        trades = (
            t
            for bars in data.values()
            for t in replay(bars, report["winner"])
            if t.entry_ts.date().isoformat() >= report["split"]
        )
        report["stress_net"] = round(
            sum(t.net - 0.0001 * t.shares * (t.entry + t.exit) for t in trades), 2
        )
    print(json.dumps(report, ensure_ascii=False), flush=True)
    if args.options:
        report["options"] = audit(data, report)
        print(report["options"])
    (DATA / "report.json").write_text(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
