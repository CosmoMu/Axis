"""Local quote-only research observations. No account, ledger or delivery data."""

from __future__ import annotations

import asyncio
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import fields
from datetime import date, datetime, timedelta
from functools import wraps
from pathlib import Path
from threading import BoundedSemaphore
from typing import TYPE_CHECKING

from app.services.flow_strategy import Bar, Signal
from app.services.flow_universe import live_symbols
from app.services.flow_weighted import Candidate, Plan, _features
from app.services.trading_calendar import ET

if TYPE_CHECKING:
    from app.integrations.flow_quotes import OptionQuote
    from app.services.flow_plan import PremiumTargets

JOURNAL_DIR = Path(__file__).resolve().parents[2] / "var" / "flow_journal"
SHADOW_PREMIUM_LIMIT = 300  # USD per standard 100-share contract
_MAX_MINUTES = 15
logger = logging.getLogger(__name__)


def _isolated(fn):
    @wraps(fn)
    def record(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception as exc:
            logger.warning("event=flow_journal_failed error_type=%s", type(exc).__name__)

    return record


def _encode(value):
    if isinstance(value, date):
        return value.isoformat()
    return {field.name: getattr(value, field.name) for field in fields(value)}


def _watchable(ask: float) -> bool:
    return 0.50 <= ask <= SHADOW_PREMIUM_LIMIT / 100


def _current(at: datetime, stamp: datetime, received: datetime) -> bool:
    minute = at.replace(second=0, microsecond=0)
    return minute <= stamp <= received < minute + timedelta(minutes=1) and max(
        at, received
    ) - stamp <= timedelta(seconds=15)


@_isolated
def _read_watches(directory: Path, now: datetime, symbols: tuple[str, ...]):
    """Recover only live watches and this minute's quota from today's local journal."""
    path = directory / f"{now:%Y-%m-%d}.jsonl"
    if not path.is_file():
        return None
    minute = now.replace(second=0, microsecond=0)
    earliest = minute - timedelta(minutes=_MAX_MINUTES)
    until, observed = {}, {}
    sampled = False
    with path.open("rb") as file:
        for line in file:
            try:
                row = json.loads(line)
                if row["version"] != 1 or row["kind"] == "bars":
                    continue
                at = datetime.fromisoformat(row["at"])
                if not earliest <= at <= now or at.astimezone(ET).date() != now.date():
                    continue
                if row["kind"] == "sample":
                    sampled |= at >= minute
                    continue
                deadline = None
                if row["kind"] == "candidate":
                    signal = row["signal"]
                    start = datetime.fromisoformat(signal["ts"])
                    if start != at.replace(second=0, microsecond=0):
                        continue
                    deadline = start + timedelta(minutes=min(_MAX_MINUTES, signal["max_minutes"]))
                    if deadline < minute:
                        continue
                elif row["kind"] != "held" or at < minute:
                    continue
                for book in row["books"]:
                    if not isinstance(book, dict) or book.get("symbol") not in symbols:
                        continue
                    code = book["code"]
                    stamp = datetime.fromisoformat(book["timestamp"])
                    received = book.get("received_at")
                    received = datetime.fromisoformat(received) if received else at
                    if (
                        not isinstance(code, str)
                        or not 0 < book["bid"] <= book["ask"]
                        or not _current(at, stamp, received)
                    ):
                        continue
                    if deadline and _watchable(book["ask"]):
                        until[code] = max(until.get(code, deadline), deadline)
                    observed[code] = max(observed.get(code, stamp), stamp)
            except (KeyError, TypeError, ValueError, OverflowError):
                # A truncated observation must not hide the rest of the session.
                continue
    return until, observed, sampled


class FlowJournal:
    """Serialize immutable snapshots off the poll loop. Drop work if disk stalls."""

    def __init__(self, directory: Path = JOURNAL_DIR, *, opening_enabled: bool = False):
        self.opening_enabled = opening_enabled
        self.directory = directory
        self._writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="flow-journal")
        self._capacity = BoundedSemaphore(128)
        self._last_bar: dict[str, datetime] = {}
        self._until: dict[str, datetime] = {}
        self._observed: dict[str, datetime] = {}
        self._sampled: datetime | None = None
        self._restored: tuple[date, tuple[str, ...]] | None = None

    @_isolated
    def _write(self, now: datetime, kind: str, row: dict) -> None:
        if kind == "candidate" and "technical" not in row:
            series, signal = row["bars"], row["signal"]
            i = len(series) - 1
            row["technical"] = Candidate(i, signal, _features(series, i, signal)).score(
                row.pop("profile")
            )
        line = json.dumps(
            dict(version=1, kind=kind, at=now, **row),
            default=_encode,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        )
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (self.directory / f"{now.astimezone(ET):%Y-%m-%d}.jsonl").open(
            "a", encoding="utf-8"
        ) as file:
            file.write(line + "\n")

    def _enqueue(self, now: datetime, kind: str, **row) -> None:
        if not self._capacity.acquire(blocking=False):
            raise BufferError("FLOW journal full")
        try:
            pending = self._writer.submit(self._write, now, kind, row)
        except Exception:
            self._capacity.release()
            raise
        pending.add_done_callback(lambda _: self._capacity.release())

    @_isolated
    def bars(self, now: datetime, fresh: dict[str, list[Bar]]) -> None:
        """Save each newly observed minute once, including late retry coverage."""
        new = {}
        symbols = live_symbols()
        for symbol, series in fresh.items():
            if symbol not in symbols or not series:
                continue
            last = self._last_bar.get(symbol)
            if not last or series[-1].ts > last:
                new[symbol] = tuple(b for b in series if not last or b.ts > last)
        if new:
            self._enqueue(
                now,
                "bars",
                series=new,
                # Include missing names too. A later ranking cannot reconstruct this poll.
                universe=symbols,
                watch_limit=SHADOW_PREMIUM_LIMIT,
                opening_version=1 if self.opening_enabled else 0,
            )
            self._last_bar.update({symbol: bars[-1].ts for symbol, bars in new.items()})

    @_isolated
    def candidate(
        self,
        now: datetime,
        plan: Plan,
        symbol: str,
        signal: Signal,
        rvol: float,
        targets: PremiumTargets,
        fresh: dict[str, list[Bar]],
        books: list[OptionQuote] | None = None,
        selected: OptionQuote | None = None,
        skip: str | None = None,
        opening: dict | None = None,
        breakout: dict | None = None,
    ) -> None:
        if symbol not in live_symbols():
            return
        observed = tuple(book for book in books or () if book.symbol == symbol)
        self._enqueue(
            now,
            "candidate",
            plan=plan.key,
            **(
                dict(
                    technical=breakout["score"],
                    breakout_at=breakout["ts"],
                    breakout_level=breakout["level"],
                    retest_at=breakout["retest_at"],
                )
                if breakout
                else dict(profile=plan.profile)
            ),
            watch_limit=SHADOW_PREMIUM_LIMIT,
            symbol=symbol,
            signal=signal,
            rvol=rvol,
            minimum=float(targets.entry),
            budget=float(targets.entry_limit),
            total_target=float(targets.total),
            bars=tuple(fresh[symbol]),
            context={s: tuple(fresh.get(s, ())) for s in ("SPY", "QQQ")},
            books=observed,
            selected=selected.code if selected else None,
            opening=opening,
            skip=skip,
        )
        # Follow every observed affordable alternative, even if production passed.
        deadline = signal.ts + timedelta(minutes=min(_MAX_MINUTES, signal.max_minutes))
        for book in observed:
            if not 0 < book.bid <= book.ask or not _current(
                now, book.timestamp, book.received_at or now
            ):
                continue
            if _watchable(book.ask):
                self._until[book.code] = max(self._until.get(book.code, deadline), deadline)
            # A later signal can supply a fresh exit book outside the entry band.
            if book.code in self._until:
                self._observed[book.code] = book.timestamp

    @_isolated
    def multi(
        self,
        now: datetime,
        symbol: str,
        signal: Signal,
        books: list[OptionQuote],
        selected: OptionQuote | None,
    ) -> None:
        """Record the confirmation screen without adding watches to the old scoring pool."""
        if symbol in live_symbols():
            self._enqueue(
                now,
                "multi",
                symbol=symbol,
                signal=signal,
                books=tuple(book for book in books if book.symbol == symbol),
                selected=selected.code if selected else None,
            )

    @_isolated
    def held(
        self, now: datetime, plan: Plan, signal: Signal, bars: list[Bar], quote: OptionQuote
    ) -> None:
        if quote.symbol not in live_symbols():
            return
        self._enqueue(
            now,
            "held",
            plan=plan.key,
            symbol=quote.symbol,
            signal=signal,
            bars=tuple(bars[-1:]),
            books=(quote,),
        )
        self._observed[quote.code] = quote.timestamp

    async def restore(self, now: datetime) -> None:
        """Recheck on the writer thread if a delayed ranking expands today's list."""
        now = now.astimezone(ET)
        key = (now.date(), live_symbols())
        if self._restored == key:
            return
        recovered = await asyncio.get_running_loop().run_in_executor(
            self._writer, _read_watches, self.directory, now, key[1]
        )
        self._restored = key
        if recovered:
            until, observed, sampled = recovered
            # Current polling can add newer watches while the file is being read.
            for code, deadline in until.items():
                self._until[code] = max(self._until.get(code, deadline), deadline)
                stamp = observed[code]
                self._observed[code] = max(self._observed.get(code, stamp), stamp)
            if sampled:
                self._sampled = now.replace(second=0, microsecond=0)

    def due(self, now: datetime) -> list[str]:
        """Reserve a single follow-up batch and reuse books already held this minute."""
        minute = now.replace(second=0, microsecond=0)
        if self._sampled and minute <= self._sampled:
            return []
        for code, until in list(self._until.items()):
            if minute > until:
                del self._until[code]
                self._observed.pop(code, None)
        codes = [code for code in self._until if self._observed[code] < minute]
        if codes:
            self._sampled = minute
        if len(codes) > 400:
            # Give overflow contracts a turn next minute without a second snapshot.
            for code in codes[:400]:
                self._until[code] = self._until.pop(code)
        return codes[:400]

    @_isolated
    def sample(self, now: datetime, codes: list[str], books: list[OptionQuote]) -> None:
        self._enqueue(now, "sample", requested=tuple(codes), books=tuple(books))
