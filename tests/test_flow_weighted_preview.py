"""Private rehearsal tests. Fake Discord transport, no credentials or market connections."""

import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import discord
import pytest

from app.bot.flow_delivery import ROOMS, TRACKER
from app.services import flow
from app.services.flow_strategy import Bar
from app.services.trading_calendar import ET
from scripts import flow_preview as batch
from scripts import flow_weighted_preview as preview

STAMP = datetime(2026, 12, 7, 9, 51, tzinfo=ET)


def session():
    bars = [Bar(STAMP + timedelta(minutes=i), 100, 100.3, 99.7, 100, 1000) for i in range(-20, 370)]
    bars[20] = Bar(STAMP, 100, 100.8, 99.9, 100.6, 1500)
    bars[21] = Bar(bars[21].ts, 101, 104, 100.5, 103, 1200)
    return bars


@pytest.fixture
def feed(monkeypatch):
    # Dispatch via the deterministic trend fixture, independent of the winning weights.
    calls = []

    async def advance(state, data, quotes, now, close, *, weighted):
        assert weighted is True
        [series] = data.values()
        assert series[-1].ts == now.replace(second=0)
        calls.append(len(series))
        await flow.advance(state, data, quotes, now, close)

    monkeypatch.setattr(preview, "advance", advance)
    return calls


@pytest.mark.asyncio
@pytest.mark.parametrize("symbol", ["AMD", "GLD"])
async def test_replay_uses_only_trigger_bars_and_does_not_quote_a_real_contract(feed, symbol):
    demo = await preview.rehearse(symbol, STAMP, session())
    assert feed == [21, 22]
    assert demo.image.startswith(b"\x89PNG")
    assert "模拟入场" in demo.entry.title and "模拟离场" in demo.exit.title
    for card in (demo.entry, demo.exit):
        assert "历史演练" in card.title and "模拟合约和报价" in card.description
        assert "不计战绩" in card.description and "手续费" in card.footer.text
    assert "净盈亏" not in str(demo.entry.to_dict())
    assert "-3.00" in str(demo.exit.to_dict())


@pytest.mark.asyncio
async def test_preview_dry_run_never_loads_secrets_or_contacts_discord(feed, monkeypatch, capsys):
    monkeypatch.setattr(preview, "load_demo", lambda: ("AMD", STAMP, session()))
    monkeypatch.setattr(preview.Settings, "load", lambda *_: pytest.fail("loaded secrets"))
    monkeypatch.setattr(discord, "Client", lambda **_: pytest.fail("connected to Discord"))
    await preview.preview(False)
    assert "Offline preview only" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_invalid_session_and_unmatched_trigger_fail_closed(feed):
    with pytest.raises(ValueError, match="session"):
        await preview.rehearse("AMD", STAMP, session()[:-1])
    with pytest.raises(ValueError, match="matching"):
        await preview.rehearse("AMD", STAMP - timedelta(minutes=1), session())


def discord_room():
    guild = MagicMock(id=preview.GUILD)
    mgr, bot, public = (MagicMock(id=i) for i in (2, 3, 4))
    guild.roles = [mgr, bot, public]
    guild.get_role.side_effect = {2: mgr, 3: bot}.get
    guild.me.roles = [bot]
    channel = MagicMock(spec=discord.TextChannel)
    channel.guild = guild
    channel.category_id = 55
    channel.name = ROOMS[TRACKER]
    channel.overwrites = {}
    guild.get_channel.side_effect = {99: channel}.get
    channel.permissions_for.side_effect = lambda role: (
        discord.Permissions.none() if role is public else discord.Permissions.all()
    )
    ids = dict(
        guild_id=guild.id,
        categories={"members": 55},
        roles={"manager": 2, "bot": 3},
        channels={TRACKER: 99},
    )
    messages = {}

    async def send(*, embed, allowed_mentions, file=None):
        assert allowed_mentions.to_dict() == discord.AllowedMentions.none().to_dict()
        assert (file is not None) == ("模拟入场" in embed.title)
        index = len(messages) + 1
        message = SimpleNamespace(id=index, author=guild.me, embeds=[embed], jump_url="testing")
        messages[index] = message
        return message

    async def history(*, limit):
        for message in list(messages.values())[-limit:]:
            yield message

    channel.history.side_effect = history
    channel.send.side_effect = send
    channel.fetch_message.side_effect = messages.__getitem__
    return guild, ids, channel, messages


@pytest.mark.asyncio
@pytest.mark.parametrize("symbol", ["AMD", "GLD"])
async def test_real_private_guard_delivery_readback_and_respect_deletion(feed, tmp_path, symbol):
    guild, ids, channel, messages = discord_room()
    demo = await preview.rehearse(symbol, STAMP, session())
    path = tmp_path / "receipt.json"
    channel.overwrites = {MagicMock(id=33): discord.PermissionOverwrite(view_channel=True)}
    with pytest.raises(PermissionError):
        await preview.publish(guild, ids, demo, path)
    channel.send.assert_not_called()
    channel.overwrites = {}
    await preview.publish(guild, ids, demo, path)
    await preview.publish(guild, ids, demo, path)
    assert channel.send.await_count == 2
    assert channel.fetch_message.await_count == 4
    del messages[2]
    with pytest.raises(KeyError):
        await preview.publish(guild, ids, demo, path)
    assert channel.send.await_count == 2


@pytest.mark.asyncio
async def test_bad_entry_readback_blocks_exit_and_duplicate_entry(feed, tmp_path):
    guild, ids, channel, _ = discord_room()
    demo = await preview.rehearse("AMD", STAMP, session())
    path = tmp_path / "receipt.json"
    channel.fetch_message.side_effect = lambda _: SimpleNamespace(author=SimpleNamespace(id=0))
    for _ in range(2):
        with pytest.raises(ValueError, match="author"):
            await preview.publish(guild, ids, demo, path)
    channel.send.assert_awaited_once()


@pytest.mark.parametrize(
    "symbol,folder", [("GLD", "cross-asset-20261212"), ("AMD", "mtf-inputs-20261212")]
)
def test_loads_requested_symbol_and_et_session(tmp_path, monkeypatch, symbol, folder):
    monkeypatch.setattr(preview, "RUN", tmp_path)
    monkeypatch.setattr(preview, "CACHE", tmp_path)
    request = {"symbol": symbol, "date": "2026-12-07", "ts": "2026-12-07T14:51:00+00:00"}
    demo = tmp_path / "demo.json"
    demo.write_text(json.dumps(request))
    (tmp_path / folder).mkdir()
    (tmp_path / folder / f"{symbol}.csv").write_text(
        "time,open,high,low,close,volume\n"
        "2026-12-04T09:51:00-05:00,100,100.8,99.9,100.6,1500\n"
        "2026-12-07T09:51:00-05:00,100,100.8,99.9,100.6,1500\n"
    )
    assert preview.load_demo() == (symbol, STAMP, session()[20:21])
    demo.write_text(json.dumps({**request, "date": "2026-12-08"}))
    with pytest.raises(ValueError, match="exact ET minute"):
        preview.load_demo()


@pytest.fixture
def batch_cards(tmp_path, monkeypatch):
    monkeypatch.setattr(batch, "DATA", tmp_path)
    monkeypatch.setattr(batch, "load", lambda symbol: session())
    monkeypatch.setattr(batch, "backtest_card", lambda report: discord.Embed(title="Report"))
    monkeypatch.setattr(batch, "render_flow_chart", lambda ticker, *_: ticker.encode())
    rows = [
        dict(
            code=batch.contract_code(symbol, "CALL", 100.6, STAMP.date()),
            start=STAMP.isoformat(),
            end=(STAMP + timedelta(minutes=1)).isoformat(),
            result={"entry": 2.0, "exit": 2.2, "net": 13.8},
            reason="TP",
        )
        for symbol in ("AMD", "SPY", "GLD")
    ]
    report = dict(
        winner=batch.RULE,
        end=str(STAMP.date()),
        options={"candidates": len(rows)},
        complete_by_symbol={"SPY": 1, "AMD": 1, "GLD": 1},
    )
    (tmp_path / "report.json").write_text(json.dumps(report))
    (tmp_path / "options.json").write_text(json.dumps(rows))
    return batch.examples()[1]


@pytest.mark.asyncio
async def test_batch_preview_is_offline_and_keeps_both_option_examples(
    batch_cards, monkeypatch, capsys
):
    assert set(batch_cards) == {"flow_market", "flow_radar", TRACKER}
    market, _ = batch_cards["flow_market"]["market"]
    assert "5 / 15 / 60" in market.description
    assert any("SPY" in field.name and "60 分" in field.value for field in market.fields)
    assert "GLD" not in str(market.to_dict())
    tracker = batch_cards[TRACKER]
    assert set(tracker) == {"etf", "stock", "results"}
    assert tracker["etf"][1] == b"GLD" and "GLD" in tracker["etf"][0].title
    assert tracker["stock"][1] == b"AMD" and "AMD" in tracker["stock"][0].title
    assert tracker["results"][0].title == "Report"
    monkeypatch.setattr(batch.Settings, "load", lambda *_: pytest.fail("loaded secrets"))
    monkeypatch.setattr(discord, "Client", lambda **_: pytest.fail("connected to Discord"))
    await batch.preview(False)
    out = capsys.readouterr().out
    assert all(f"{TRACKER} {kind} " in out for kind in tracker)


@pytest.mark.asyncio
async def test_batch_receipts_survive_retry_and_prevent_cross_layout_posts(
    batch_cards, tmp_path, monkeypatch
):
    guild = SimpleNamespace(id=batch.GUILD, me=SimpleNamespace(id=123))
    ids = {"guild_id": guild.id, "channels": dict(zip(batch_cards, [1, 2, 3], strict=True))}
    rooms = {key: MagicMock(spec=discord.TextChannel) for key in batch_cards}
    messages = {}
    for room in rooms.values():
        room.fetch_message.side_effect = messages.__getitem__

    async def fake_deliver(room, card, *, image):
        if image:
            card.set_image(url="attachment://axis.png")
        idx = len(messages) + 1
        messages[idx] = SimpleNamespace(id=idx, author=guild.me, embeds=[card], jump_url="test")
        return messages[idx]

    monkeypatch.setattr(batch, "private_room", lambda g, i, key: rooms[key])
    monkeypatch.setattr(batch, "deliver", fake_deliver)
    legacy = tmp_path / "legacy.json"
    legacy.write_text(json.dumps({"flow_market": 1}))
    with pytest.raises(ValueError, match="layout"):
        await batch.publish(guild, ids, batch_cards, legacy)
    assert not messages
    path = tmp_path / "receipts.json"
    await batch.publish(guild, ids, batch_cards, path)
    await batch.publish(guild, ids, batch_cards, path)
    assert len(messages) == 5 and rooms[TRACKER].fetch_message.await_count == 6
    receipts = json.loads(path.read_text())
    assert len({receipts[k] for k in ("stock", "etf", "results")}) == 3
    del messages[receipts["stock"]]
    with pytest.raises(KeyError):
        await batch.publish(guild, ids, batch_cards, path)
    assert len(messages) == 4
    ids["channels"][TRACKER] += 1
    with pytest.raises(ValueError, match="layout"):
        await batch.publish(guild, ids, batch_cards, path)
