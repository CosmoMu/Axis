"""One private SPY closing-window watch per session. No auction feed or order access."""

from __future__ import annotations

import asyncio
import logging
import math
from datetime import datetime, timedelta
from decimal import Decimal

from app.integrations.flow_quotes import (
    MAX_SNAPSHOT_AGE,
    OptionQuote,
    PollQuotes,
    _lotto_contract,
    lotto_codes,
)
from app.services.flow_etf import _allowed
from app.services.flow_plan import lotto_plan, step_plan
from app.services.flow_strategy import Bar, _sessions
from app.services.flow_weighted import breakout_volume

log = logging.getLogger(__name__)
KEY = "spy_lotto"
CONFIRM_KEY = "spy_lotto_confirmation"
MIN = timedelta(minutes=1)
ENTRY_WINDOW = timedelta(seconds=26)
EXITS = {
    "TP_FINAL": "买一达到 +40% 目标",
    "TRAIL_SL": "买一触及移动 SL",
    "PREMIUM_SL": "买一触及 SL",
}


def setup(rows: list[Bar]) -> dict | None:
    """15:45 direction vs 15:40. The trigger minute never sets its own boundary."""
    move = rows[-1].close - rows[-6].close
    if not move:
        return None
    prior = rows[-6:-1]
    return {
        "side": "CALL" if move > 0 else "PUT",
        "level": max(b.high for b in prior) if move > 0 else min(b.low for b in prior),
    }


def breakout(item: dict, rows: list[Bar]) -> bool:
    volume = sum(b.volume for b in rows)
    if volume <= 0:
        return False
    vwap = sum((b.high + b.low + b.close) * b.volume for b in rows) / (3 * volume)
    spot = rows[-1].close
    rvol = breakout_volume(rows, len(rows) - 1)
    item.update(spot=spot, vwap=vwap, rvol=rvol, asof=rows[-1].ts.isoformat())
    d = 1 if item["side"] == "CALL" else -1
    return d * (spot - item["level"]) > 0 and d * (spot - vwap) > 0 and rvol >= 1


def _fresh(q: OptionQuote, now: datetime) -> bool:
    minute = now.replace(second=0, microsecond=0)
    return bool(
        _lotto_contract(q.code, now.date()) == (q.symbol, q.expiry, q.strike, q.side)
        and 0 < q.bid <= q.ask < math.inf
        and q.bid_size
        and q.bid_size > 0
        and q.ask_size
        and q.ask_size > 0
        and q.received_at
        and q.received_at.tzinfo
        and q.timestamp.tzinfo
        and minute <= q.timestamp <= q.received_at < minute + MIN
        and max(q.received_at, now) - q.timestamp <= MAX_SNAPSHOT_AGE
    )


async def _books(feed: PollQuotes, codes: list[str], now: datetime) -> dict[str, OptionQuote]:
    try:
        async with asyncio.timeout(3):
            books = await feed.lotto_quotes(codes, now)
        return {c: q for c, q in books.items() if c in codes and c == q.code and _fresh(q, now)}
    except Exception as exc:
        log.warning("event=flow_lotto_quote_failed error_type=%s", type(exc).__name__)
        return {}


async def _pick(item: dict, feed: PollQuotes, now: datetime) -> OptionQuote | None:
    side = item["side"]
    # Lock the displayed contract. Do not chase another strike on confirmation.
    codes = (
        [item["code"]] if item.get("code") else list(lotto_codes(item["spot"], side, now.date()))
    )
    books = await _books(feed, codes, now)
    candidates = []
    for q in books.values():
        delta = q.delta if side == "CALL" else -q.delta if q.delta is not None else None
        if (
            q.side != side
            or delta is None
            or not 0.25 <= delta <= 0.60
            or not 0.25 <= q.ask <= 1.00
            or q.theta is None
            or not math.isfinite(q.theta)
            or q.theta > 0
            or q.received_at >= now.replace(second=0, microsecond=0) + ENTRY_WINDOW
        ):
            continue
        bid, ask = Decimal(str(q.bid)), Decimal(str(q.ask))
        spread = 2 * (ask - bid) / (ask + bid)
        if spread <= Decimal("0.04"):
            candidates.append((abs(delta - 0.45), spread, abs(q.strike - item["spot"]), q))
    return min(candidates, key=lambda row: row[:3])[-1] if candidates else None


def _end(item: dict, reason: str, at: datetime, q: OptionQuote | None = None) -> None:
    item.update(
        phase="closed",
        reason=reason,
        asof=at.isoformat(),
        bid=q.bid if q else None,
        quote_at=q.timestamp.isoformat() if q else None,
    )


def receipt_key(state: dict) -> str:
    """A later confirmation gets its own message. Direct and legacy entries keep theirs."""
    receipts = state.get("receipts", {})
    if state[KEY]["phase"] in ("active", "closed") and (
        CONFIRM_KEY in receipts or receipts.get(KEY + "_slot") == "watch"
    ):
        return CONFIRM_KEY
    return KEY


def pending_close(state: dict) -> bool:
    """Retry an interrupted final edit independently of the daily reports."""
    item = state.get(KEY)
    if not item or item.get("shadow") or item["phase"] not in ("closed", "skip"):
        return False
    receipts = state.get("receipts", {})
    marker = receipt_key(state)
    return type(receipts.get(marker)) is int and receipts.get(marker + "_slot") != item["phase"]


def finish_lotto(state: dict) -> None:
    """Recovery after an outage must not substitute a later or next-day quote."""
    item = state.get(KEY)
    if not item:
        return
    if item["phase"] == "active":
        _end(item, "收盘前结束跟踪", datetime.fromisoformat(item["finish"]))
    elif item["phase"] == "watch":
        item.update(phase="skip", reason="观察窗口已结束，未确认")


async def _track(item: dict, feed: PollQuotes, now: datetime, minute: datetime) -> None:
    end = datetime.fromisoformat(item["finish"])
    if minute > end:
        _end(item, "收盘前结束跟踪", end)
        return
    q = (await _books(feed, [item["code"]], now)).get(item["code"])
    if not q:
        if (
            item.get("quote_at")
            and now - datetime.fromisoformat(item["quote_at"]) > MAX_SNAPSHOT_AGE
        ):
            item.update(bid=None, quote_at=None, asof=minute.isoformat())
        if minute == end and now.second >= 25:
            _end(item, "收盘前结束跟踪", end)
        return
    if q.timestamp <= datetime.fromisoformat(item["entry_at"]):
        return
    plan = item["plan"]
    if plan["last_at"] and q.timestamp <= datetime.fromisoformat(plan["last_at"]):
        return
    reason = step_plan(plan, q, confirmed=False)
    item.update(
        bid=q.bid,
        quote_at=q.timestamp.isoformat(),
        asof=minute.isoformat(),
        peak=plan["peak"],
        sl=plan["sl"],
        tp1=plan["stage"] >= 1,
    )
    if reason or minute == end:
        _end(item, EXITS.get(reason, "收盘前结束跟踪"), minute, q)


async def advance_lotto(
    state: dict,
    bars: dict[str, list[Bar]],
    feed: PollQuotes,
    now: datetime,
    close: datetime,
    *,
    shadow: bool = False,
) -> None:
    """Choose delivery mode only when starting a watch. Restarts keep the saved mode."""
    minute = now.replace(second=0, microsecond=0)
    start, cutoff, end = close - 15 * MIN, close - 6 * MIN, close - 2 * MIN
    if not start <= minute < close or state.get("finished"):
        return
    item = state.get(KEY)
    initial = item is None
    if not initial:
        if item["phase"] in ("closed", "skip"):
            return
        shadow = item.get("shadow", False)
    if not shadow:
        receipt = state.get("receipts", {}).get(KEY if initial else receipt_key(state))
        if receipt == "deleted":
            return
        if not initial and not receipt:
            # Never follow an unacknowledged confirmation. Publication can recover its ID.
            if item["phase"] == "watch" and minute > start:
                item.update(phase="skip", reason="起始提醒未送达，取消跟踪")
            return
    if initial:
        if minute != start:
            return
        item = dict(start=start.isoformat(), cutoff=cutoff.isoformat(), finish=end.isoformat())
        if shadow:
            item["shadow"] = True
    elif item["phase"] == "active":
        await _track(item, feed, now, minute)
        return
    if minute > cutoff:
        item.update(phase="skip", reason="截止时未同时满足突破、量能和均价条件")
        return
    if not initial and item.get("asof") == minute.isoformat():
        return
    rows = _sessions(bars.get("SPY", ()), complete=False).get(start.date())
    if not rows or rows[-1].ts != minute or len(rows) < 21 or rows[-1].volume <= 0:
        if now.second < 20:
            return
        item.update(phase="skip", reason="SPY 分钟行情缺失或不连续")
        state[KEY] = item
        return
    if initial:
        state[KEY] = item
        item.update(phase="skip", reason="最近 5 分钟方向不明确")
        context = setup(rows)
        if not context:
            return
        item.update(context)
    elif datetime.fromisoformat(item["asof"]) != minute - MIN:
        item.update(phase="skip", reason="观察中断，不追补突破")
        return
    if now >= minute + ENTRY_WINDOW:
        item.update(phase="skip", reason="行情到达过晚，本次不追价")
        return
    if not _allowed(state, "SPY", item["side"], minute):
        item.update(phase="skip", reason="SPY 正在跟踪、冷却中或已达到当日风控限制")
        return
    confirmed = breakout(item, rows)
    if not initial and not confirmed:
        if minute == cutoff:
            item.update(phase="skip", reason="截止时未同时满足突破、量能和均价条件")
        return
    q = await _pick(item, feed, now)
    if q is None:
        item.update(phase="skip", reason="未取得符合价格、价差及流动性要求的当日合约")
        return
    item.pop("reason", None)
    item.update(
        phase="watch",
        code=q.code,
        contract=f"SPY {q.expiry:%m/%d} {q.strike:g}{q.side[0]}",
        ask=q.ask,
        quote_at=q.timestamp.isoformat(),
    )
    if confirmed:
        plan = lotto_plan(q.ask)
        item.update(
            phase="active",
            plan=plan,
            entry=q.ask,
            entry_at=q.timestamp.isoformat(),
            bid=q.bid,
            sl=plan["sl"],
            tp1=False,
            peak=None,
        )


def needs_poll(state: dict) -> bool:
    item = state.get(KEY)
    return bool(
        item
        and item["phase"] == "active"
        and (item.get("shadow") or state.get("receipts", {}).get(receipt_key(state)) != "deleted")
    )
