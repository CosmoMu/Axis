"""Offline checks for shared breakout observations and their entry receipts."""

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from app.bot.flow_retest_cards import marker, publish_retests, retest_card
from app.services.flow_universe import session_symbols
from app.services.trading_calendar import ET

AT = datetime(2026, 12, 17, 10, 24, tzinfo=ET)
MINUTE = timedelta(minutes=1)
SETUP = dict(
    symbol="AAPL",
    ts=AT.isoformat(),
    side="CALL",
    level=327.775,
    score=65,
    rvol=1.773,
    deadline=(AT + 5 * MINUTE).isoformat(),
    status="waiting",
)


def _sender(state):
    async def record(room, key, card, *, slot, silent):
        receipts = state.setdefault("receipts", {})
        assert silent is (key in receipts)
        receipts.setdefault(key, 101)
        receipts[key + "_slot"] = slot

    return AsyncMock(side_effect=record)


def test_observation_has_original_boundary_and_direction_specific_test():
    card = retest_card(SETUP)
    assert "看涨观察" in card.title and "仅观察" in card.footer.text
    assert "突破位 $327.775" in card.description and "65/100" in card.description
    assert "量比 1.77 倍" in card.description and "回踩线高点" in card.description
    assert "2026-12-17 10:24 ET" in card.description and "10:29 ET" in card.description
    put = dict(SETUP, side="PUT", level=325, score=75)
    card = retest_card(put)
    assert "跌破位 $325.00" in card.description and "缩量反抽" in card.description
    assert "上影" in card.description and "反抽线低点" not in card.description
    armed = retest_card(dict(put, score=74, status="armed", pivot=324.1234))
    assert "待二次跌破" in armed.title and "低于反抽线低点 **$324.1234**" in armed.description


@pytest.mark.asyncio
async def test_dual_ledger_one_message_restart_and_receipt_specific_confirmation():
    state = {"retests": [SETUP.copy()]}
    trend = {"retests": [dict(SETUP, ts=AT.astimezone(UTC).isoformat())]}
    send = _sender(state)
    await publish_retests(state, trend, send, AT)
    await publish_retests(state, trend, send, AT + timedelta(seconds=45))
    send.assert_awaited_once()
    assert send.await_args.args[:2] == ("flow_radar", marker(SETUP))
    assert send.await_args.kwargs["silent"] is False

    state, trend = json.loads(json.dumps([state, trend]))
    send = _sender(state)
    for book in (state, trend):
        book["retests"][0].update(status="armed", pivot=328.15)
    await publish_retests(state, trend, send, AT + MINUTE)
    send.assert_awaited_once()
    assert "$328.15" in send.await_args.args[2].description
    state["retests"][0]["status"] = "unpriced"
    state["receipts"]["entry0"] = 909  # Wrong strategy's entry.
    item = trend["retests"][0]
    item.update(status="sending", entry_index=0)
    trend["trades"] = [{}]
    for bad in (None, 0, -1, True, "deleted", "123"):
        trend["receipts"] = {"entry0": bad}
        await publish_retests(state, trend, send, AT + 2 * MINUTE)
        assert item["status"] == "sending"
        send.assert_awaited_once()
    trend["receipts"]["entry0"] = 123
    await publish_retests(state, trend, send, AT + 2 * MINUTE)
    await publish_retests(state, trend, send, AT + 3 * MINUTE)
    assert item["status"] == "confirmed"
    assert send.await_count == 2
    assert "交易信号" in send.await_args.args[2].description
    assert all(c.kwargs["silent"] and c.args[1] == marker(SETUP) for c in send.await_args_list)


@pytest.mark.asyncio
async def test_different_levels_are_distinct_and_gold_is_not_sent_or_edited():
    state = {"retests": [SETUP.copy(), dict(SETUP, level=327.7749), dict(SETUP, symbol="GLD")]}
    send = _sender(state)
    await publish_retests(state, None, send, AT)
    assert [c.args[0] for c in send.await_args_list] == ["flow_radar", "flow_radar"]
    assert len({c.args[1] for c in send.await_args_list}) == 2
    gold = state["retests"][-1]
    state["receipts"][marker(gold)] = 303
    gold["status"] = "failed"
    await publish_retests(state, None, send, AT + MINUTE)
    assert send.await_count == 2


@pytest.mark.asyncio
async def test_ranked_and_fixed_stock_retests_share_the_active_equities():
    state = {"retests": [dict(SETUP, symbol=s) for s in ("MU", "AVGO", "GLD", "QQQ", "XYZ")]}
    send = _sender(state)
    with session_symbols(["AVGO"]):
        await publish_retests(state, None, send, AT)
    assert [call.args[2].title.split()[0] for call in send.await_args_list] == ["MU", "AVGO"]


@pytest.mark.asyncio
async def test_no_late_new_post_after_delay_or_failed_initial_delivery_and_no_recreation():
    state = {"retests": [SETUP.copy(), dict(SETUP, symbol="AMD")]}
    clock = iter([AT + timedelta(seconds=59), AT + MINUTE])
    send = AsyncMock()  # No receipt on failure.
    await publish_retests(state, None, send, lambda: next(clock))
    await publish_retests(state, None, send, AT + MINUTE)
    send.assert_awaited_once()
    assert send.await_args.args[0] == "flow_radar"

    # With receipts, a failed AAPL setup is edited once and a deleted AMD card stays gone.
    state["receipts"] = {marker(SETUP): 100, marker(state["retests"][1]): "deleted"}
    send = _sender(state)
    for item in state["retests"]:
        item["status"] = "failed"
    await publish_retests(state, None, send, AT + 2 * MINUTE)
    await publish_retests(state, None, send, AT + 3 * MINUTE)
    send.assert_awaited_once()
    assert send.await_args.kwargs["silent"] and send.await_args.args[0] == "flow_radar"
    assert "连续两根" in send.await_args.args[2].description


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["missed", "finish", "timeout", "pending_close"])
async def test_only_edit_an_existing_observation_to_expire_it(reason):
    item = SETUP.copy()
    state = {"retests": [item]}
    send = _sender(state)
    await publish_retests(state, None, send, AT)
    if reason in ("missed", "finish"):
        item.update(status="sending", entry_index=0)
        state["trades"] = [{"missed_entry": reason == "missed"}]
    state["finished"] = reason in ("finish", "pending_close")
    await publish_retests(state, None, send, AT + (6 if reason == "timeout" else 2) * MINUTE)
    assert item["status"] == "expired"
    assert send.await_count == 2 and "已过期" in send.await_args.args[2].title
    assert send.await_args.kwargs["silent"]
