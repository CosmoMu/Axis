"""Local quote-only research observations. No account, ledger or delivery data."""

from __future__ import annotations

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
from app.services.flow_weighted import Candidate, Plan, _features
from app.services.trading_calendar import ET

if TYPE_CHECKING:
    from app.integrations.flow_quotes import OptionQuote
    from app.services.flow_plan import PremiumTargets

JOURNAL_DIR = Path(__file__).resolve().parents[2] / "var" / "flow_journal"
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


class FlowJournal:
    """Serialize immutable snapshots off the poll loop. Drop work if disk stalls."""

    def __init__(self, directory: Path = JOURNAL_DIR):
        self.directory = directory
        self._writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="flow-journal")
        self._capacity = BoundedSemaphore(128)
        self._last_bar: dict[str, datetime] = {}
        self._until: dict[str, datetime] = {}
        self._observed: dict[str, datetime] = {}
        self._sampled: datetime | None = None

    @_isolated
    def _write(self, now: datetime, kind: str, row: dict) -> None:
        if kind == "candidate":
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
        for symbol, series in fresh.items():
            last = self._last_bar.get(symbol)
            if not last or series[-1].ts > last:
                new[symbol] = tuple(b for b in series if not last or b.ts > last)
        if new:
            self._enqueue(now, "bars", series=new)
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
    ) -> None:
        observed = tuple(books or ())
        self._enqueue(
            now,
            "candidate",
            plan=plan.key,
            profile=plan.profile,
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
            skip=skip,
        )
        # Follow every observed affordable alternative, even if production passed.
        deadline = signal.ts + timedelta(minutes=min(15, signal.max_minutes))
        for book in observed:
            if 0.50 <= book.ask <= 1:
                self._until[book.code] = max(self._until.get(book.code, deadline), deadline)
                self._observed[book.code] = signal.ts

    @_isolated
    def held(
        self, now: datetime, plan: Plan, signal: Signal, bars: list[Bar], quote: OptionQuote
    ) -> None:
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
        return codes[:400]

    @_isolated
    def sample(self, now: datetime, codes: list[str], books: list[OptionQuote]) -> None:
        self._enqueue(now, "sample", requested=tuple(codes), books=tuple(books))
