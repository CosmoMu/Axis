"""Export validated, unadjusted US cash-session minute bars from quote-only OpenD.

Run with .venv/bin/python scripts/flow_history.py --end 2026-12-11 --sessions 90
The CSV time column is the bar's END in America/New_York, including the UTC offset.
"""

from __future__ import annotations

import argparse
import csv
import math
import sys
import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile
from zoneinfo import ZoneInfo

import exchange_calendars as xcals
import moomoo as m
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.integrations.flow_quotes import SYMBOLS  # noqa: E402
from app.services.flow_universe import ACTIVE_SYMBOLS  # noqa: E402

ET = ZoneInfo("America/New_York")


def expected_times(end: date, sessions: int) -> list[datetime]:
    if not 1 <= sessions <= 120:
        raise ValueError("Specify 1–120 completed sessions")
    cal = xcals.get_calendar("XNYS")
    last = cal.date_to_session(end, direction="previous")
    if cal.session_close(last) > datetime.now(UTC):
        raise ValueError("Choose a completed session")
    times = []
    for day in cal.sessions_window(last, -sessions):
        ts = cal.session_open(day).to_pydatetime().astimezone(ET)
        close = cal.session_close(day)
        while ts < close:
            ts += timedelta(minutes=1)
            times.append(ts)
    return times


def download(q: m.OpenQuoteContext, symbol: str, expected: list[datetime]) -> None:
    code = f"US.{symbol}"
    start, end = (expected[i].date().isoformat() for i in (0, -1))
    rows = {}
    page = None
    while True:
        for attempt in range(4):
            ret, frame, next_page = q.request_history_kline(
                code,
                start=start,
                end=end,
                ktype=m.KLType.K_1M,
                session=m.Session.RTH,
                autype=m.AuType.NONE,
                max_count=1000,
                page_req_key=page,
            )
            if ret == m.RET_OK:
                break
            if attempt == 3:
                raise RuntimeError(f"{symbol} history failed after retries")
            time.sleep(2**attempt)
        for bar in frame.itertuples(index=False):
            stamp = datetime.fromisoformat(bar.time_key).replace(tzinfo=ET)
            prices = (bar.open, bar.high, bar.low, bar.close)
            if (
                stamp in rows
                or bar.code != code
                or bar.volume < 0
                or not all(math.isfinite(x) and bar.low <= x <= bar.high and x > 0 for x in prices)
            ):
                raise ValueError(f"{symbol} invalid or duplicate bar {stamp}")
            rows[stamp] = (*prices, int(bar.volume))
        if next_page is None:
            break
        if next_page == page or frame.empty:
            raise RuntimeError(f"{symbol} history pagination stalled")
        page = next_page
        time.sleep(0.03)
    missing = set(expected) - rows.keys()
    extra = rows.keys() - set(expected)
    if missing or extra:
        raise ValueError(
            f"{symbol} RTH mismatch: missing {len(missing)} {sorted(missing)[:2]}, "
            f"extra {len(extra)} {sorted(extra)[:2]}"
        )
    directory = ROOT / "var" / "flow"
    directory.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", dir=directory, newline="", delete=False) as f:
        writer = csv.writer(f)
        writer.writerow(("time", "open", "high", "low", "close", "volume"))
        writer.writerows((ts.isoformat(), *rows[ts]) for ts in expected)
    Path(f.name).replace(directory / f"{symbol}.csv")
    zero = sum(row[-1] == 0 for row in rows.values())
    print(f"{symbol} {start}..{end} valid={len(rows)} zero_volume={zero}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--end", type=date.fromisoformat, required=True)
    parser.add_argument("--sessions", type=int, default=90)
    parser.add_argument("--symbols", choices=SYMBOLS, nargs="+", default=ACTIVE_SYMBOLS)
    args = parser.parse_args()
    expected = expected_times(args.end, args.sessions)
    symbols = tuple(dict.fromkeys(args.symbols))
    config = dotenv_values(ROOT / ".env")
    q = m.OpenQuoteContext(
        host=config.get("MOOMOO_OPEND_HOST") or "127.0.0.1",
        port=int(config.get("MOOMOO_OPEND_PORT") or 11111),
    )
    try:
        ret, quota = q.get_history_kl_quota(get_detail=True)
        if ret != m.RET_OK or quota[1] < len(symbols):
            raise RuntimeError("Insufficient or unavailable history quota")
        print(f"History quota remaining={quota[1]} requested_symbols={len(symbols)}", flush=True)
        for symbol in symbols:
            download(q, symbol, expected)
            time.sleep(0.55)
    finally:
        q.close()


if __name__ == "__main__":
    main()
