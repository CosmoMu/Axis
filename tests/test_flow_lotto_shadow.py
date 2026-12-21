"""Shadow Lotto watches survive restarts without any Discord state."""

import json
from unittest.mock import AsyncMock

import pytest

from app.bot.flow_lotto_card import publish_lotto
from app.services.flow_lotto import (
    CONFIRM_KEY,
    KEY,
    MIN,
    advance_lotto,
    finish_lotto,
    needs_poll,
    pending_close,
)
from tests.test_flow_lotto import CLOSE, START, bars, book, feed, session

pytestmark = pytest.mark.asyncio


async def test_shadow_watch_confirmation_and_exit_ignore_delivery_after_restart():
    state = session()
    del state["receipts"]
    send, recover = AsyncMock(), AsyncMock()
    for n, (bid, phase) in enumerate(
        [(0.49, "watch"), (0.59, "active"), (0.73, "active"), (0.55, "closed")]
    ):
        now = START + n * MIN
        await advance_lotto(state, bars(n), feed(book(now, bid=bid)), now, CLOSE, shadow=n == 0)
        state = json.loads(json.dumps(state))
        await publish_lotto(state, send, now, recover=recover)
        item = state[KEY]
        assert item["shadow"] is True and item["phase"] == phase
        assert needs_poll(state) == (phase == "active")
        assert not pending_close(state)
        assert "receipts" not in state
        assert not state["trades"] and not state["trend"]["trades"]
    assert item["entry"] == 0.60 and item["tp1"] and "移动 SL" in item["reason"]
    send.assert_not_awaited()
    recover.assert_not_awaited()


@pytest.mark.parametrize("confirmed", [False, True])
async def test_shadow_expiry_never_retries_or_edits_a_card(confirmed):
    state = session()
    await advance_lotto(
        state, bars(first=0 if confirmed else 1), feed(book()), START, CLOSE, shadow=True
    )
    if not confirmed:
        await advance_lotto(state, {}, feed(None), START + 10 * MIN, CLOSE)
        assert "截止" in state[KEY]["reason"]
    finish_lotto(state)
    assert state[KEY]["phase"] == ("closed" if confirmed else "skip")
    assert not needs_poll(state)
    # An unrelated or stale ID must never make shadow state publishable.
    state["receipts"][KEY] = 123
    assert not pending_close(state)
    send, recover = AsyncMock(), AsyncMock()
    await publish_lotto(state, send, CLOSE, recover=recover)
    send.assert_not_awaited()
    recover.assert_not_awaited()


async def test_shadow_respects_open_spy_position_and_suppresses_skip_card():
    state = session()
    trade = dict(symbol="SPY", entry_at=(START - MIN).isoformat(), signal={"direction": "PUT"})
    state["trend"]["trades"].append(trade)
    provider = feed(book())
    await advance_lotto(state, bars(), provider, START, CLOSE, shadow=True)
    assert state[KEY]["shadow"] and "风控" in state[KEY]["reason"]
    provider.source.lotto_quotes.assert_not_awaited()
    send = AsyncMock()
    await publish_lotto(state, send, START)
    send.assert_not_awaited()
    assert not state["receipts"]


async def test_existing_live_watch_still_needs_a_confirmation_receipt_under_shadow_default():
    state = session()
    await advance_lotto(state, bars(), feed(book()), START, CLOSE)
    state["receipts"] = {KEY: 101, KEY + "_slot": "watch"}
    now = START + MIN
    await advance_lotto(state, bars(1), feed(book(now)), now, CLOSE, shadow=True)
    assert "shadow" not in state[KEY]
    send = AsyncMock()
    await publish_lotto(state, send, now)
    assert send.await_args.args[1] == CONFIRM_KEY
    provider = feed(book(now + MIN, bid=0.72))
    await advance_lotto(state, {}, provider, now + MIN, CLOSE, shadow=True)
    provider.source.lotto_quotes.assert_not_awaited()
    state["receipts"][CONFIRM_KEY] = 202
    await advance_lotto(state, {}, provider, now + MIN, CLOSE, shadow=True)
    assert pending_close(state)
    await publish_lotto(state, send, now + MIN)
    assert send.await_count == 2
    assert send.await_args.args[1] == CONFIRM_KEY and send.await_args.kwargs["silent"]
