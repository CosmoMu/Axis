"""Rehearse one weighted entry/exit in isolation. Discord is opt-in via --send."""

from __future__ import annotations

import argparse
import asyncio
import csv
import fcntl
import json
import ssl
import sys
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path

import aiohttp
import certifi
import discord

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.bot.flow_chart import render_flow_chart  # noqa: E402
from app.bot.flow_delivery import (  # noqa: E402
    ROOMS,
    TRACKER,
    deliver,
    option_room,
    private_room,
    trade_card,
)
from app.config import Settings  # noqa: E402
from app.db.bootstrap import load_discord_ids  # noqa: E402
from app.integrations.flow_quotes import (  # noqa: E402
    SYMBOLS,
    OptionQuote,
    _parse_contract,
    contract_code,
)
from app.services.flow import advance, restore_signal  # noqa: E402
from app.services.flow_strategy import Bar, _close, _sessions  # noqa: E402
from app.services.flow_weighted import ACTIVE  # noqa: E402
from app.services.trading_calendar import ET  # noqa: E402

GUILD = 1543309921066684567
CACHE = ROOT / "var" / "flow"
RUN = CACHE / "weighted-20261212"


class FixedBook:
    """Fixed synthetic bid/ask. Does not import the broker SDK or request a quote."""

    async def select(self, symbol, side, spot, now):
        code = contract_code(symbol, side, spot, now.date())
        parts = _parse_contract(code, now.date())
        if not parts:
            raise ValueError("Invalid rehearsal contract")
        self.quote = OptionQuote(code, 1.99, 2.00, now, *parts)
        return self.quote

    async def quotes(self, codes, now):
        if codes != [self.quote.code]:
            raise ValueError("Unexpected rehearsal exit")
        return {self.quote.code: replace(self.quote, timestamp=now)}


@dataclass(frozen=True)
class Rehearsal:
    symbol: str
    stamp: datetime
    entry: discord.Embed
    exit: discord.Embed
    image: bytes


def load_demo() -> tuple[str, datetime, list[Bar]]:
    request = json.loads((RUN / "demo.json").read_text())
    symbol = request["symbol"]
    stamp = datetime.fromisoformat(request["ts"])
    if symbol not in SYMBOLS or not stamp.tzinfo:
        raise ValueError("Invalid ticker or missing timezone")
    stamp = stamp.astimezone(ET)
    if stamp.date().isoformat() != request["date"] or stamp.second or stamp.microsecond:
        raise ValueError("Expected an exact ET minute on the requested session")
    folder = "cross-asset-20261212" if symbol == "GLD" else "mtf-inputs-20261212"
    with (CACHE / folder / f"{symbol}.csv").open() as file:
        rows = csv.reader(file)
        next(rows)
        series = [
            Bar(datetime.fromisoformat(ts).astimezone(ET), *map(float, prices))
            for ts, *prices in rows
            if ts[:10] == request["date"]
        ]
    return symbol, stamp, series


def marked_card(trade: dict, *, closed: bool) -> discord.Embed:
    card = trade_card(trade, demo=True, closed=closed)
    card.title = f"历史演练 · {card.title}"
    card.description = f"**模拟合约和报价 · 不计战绩**\n{card.description}"
    card.set_footer(text="AXIS · 固定买一 $1.99 / 卖一 $2.00 · 仅演示价差和手续费")
    if (
        len(card) > 6000
        or len(card.description) > 4096
        or any(len(f.value) > 1024 for f in card.fields)
    ):
        raise ValueError("Discord embed limit")
    return card


def historical_cards(trade: dict, report: dict) -> tuple[discord.Embed, discord.Embed]:
    """Reprice a completed rehearsal for display only, never inject prints into a feed."""
    signal = restore_signal(trade)
    start = signal.ts
    end = datetime.fromisoformat(trade["trigger"])
    row = report["demo"]
    if (
        report["plan"] != ACTIVE.key
        or row["status"] != "matched"
        or row["code"] != trade["code"]
        or row["ts"] != start.isoformat()
        or row["exit_trigger"] != end.isoformat()
        or row["reference"] != signal.reference
        or row["reason"] != trade["reason"]
        or row["entry_minute"] != (start + timedelta(minutes=1)).isoformat()
        or row["exit_minute"] != (end + timedelta(minutes=1)).isoformat()
    ):
        raise ValueError("Option print replay does not match this trigger")
    entry, exit_price = row["entry"], row["exit"]
    if not 0 < entry < float("inf") or not 0 < exit_price < float("inf"):
        raise ValueError("Invalid option prints")
    net = round((exit_price - entry) * 100 - 2 - (entry + exit_price), 2)
    stress = round((exit_price - entry) * 100 - 2 - 2 * (entry + exit_price), 2)
    if net != row["net"] or stress != row["stress"]:
        raise ValueError("Incorrect option print return")
    replay = dict(
        trade,
        entry=entry,
        exit=exit_price,
        net=net,
        entry_at=row["entry_minute"],
        exit_at=row["exit_minute"],
    )

    def render(closed):
        card = trade_card(replay, demo=True, closed=closed)
        card.title = f"历史演练 · {card.title}"
        card.description = (
            f"**历史成交回放 · 不计战绩** · {start:%Y-%m-%d} ET\n"
            f"{start:%H:%M} 触发 · {signal.reason}"
        )
        if closed:
            card.add_field(
                name=f"{end:%H:%M} 触发离场 · 成本压力测试",
                value=f"若单边滑点升至 2%，净盈亏 {stress:+.2f} 美元。",
                inline=False,
            )
        card.set_footer(text="AXIS · 决策后下一分钟首笔成交 · 单边滑点 1% 和费用 $1 · 非实盘")
        return card

    return render(False), render(True)


async def rehearse(symbol: str, stamp: datetime, bars: list[Bar], *, report=None) -> Rehearsal:
    close = _close(stamp.date())
    series = _sessions(bars, complete=True).get(stamp.date())
    if not close or not series or len(series) != len(bars):
        raise ValueError("Missing or invalid rehearsal session")
    start = next((i for i, b in enumerate(series) if b.ts == stamp), None)
    if start is None:
        raise ValueError("Missing rehearsal trigger bar")
    feed = FixedBook()
    state = {}
    # Only expose completed bars to the real signal and exit paths. No DB or scheduler.
    for i in range(start, len(series)):
        now = series[i].ts.replace(second=8)
        history = series[: i + 1]
        await advance(state, {symbol: history}, feed, now, close, weighted=True)
        if len(state["trades"]) != 1 or state["trades"][0].get("proxy"):
            raise ValueError("Expected exactly one matching simulated option trade")
        trade = state["trades"][0]
        if i == start:
            signal = restore_signal(trade)
            if signal.ts != stamp:
                raise ValueError("Unexpected rehearsal signal")
            entry = marked_card(trade, closed=False)
            image = render_flow_chart(symbol, history, signal)
        elif "net" in trade:
            if report is not None:
                entry, exit_card = historical_cards(trade, report)
            else:
                exit_card = marked_card(trade, closed=True)
            return Rehearsal(symbol, stamp, entry, exit_card, image)
    raise ValueError("No priced rehearsal exit")


def verify(message, bot_id, card, image):
    if message.author.id != bot_id or len(message.embeds) != 1:
        raise ValueError("Unexpected Discord rehearsal author or embed count")
    actual = message.embeds[0]
    if (
        actual.title != card.title
        or actual.description != card.description
        or actual.footer.text != card.footer.text
        or [(f.name, f.value) for f in actual.fields] != [(f.name, f.value) for f in card.fields]
        or (image and not actual.image.url)
    ):
        raise ValueError("Discord rehearsal readback mismatch")


async def publish(guild, ids: dict, demo: Rehearsal, path: Path):
    if guild.id != GUILD or ids["guild_id"] != GUILD:
        raise ValueError("Wrong rehearsal guild")
    key = option_room(demo.symbol)
    if key != TRACKER:
        raise ValueError("Unexpected option rehearsal destination")
    target = dict(symbol=demo.symbol, ts=demo.stamp.isoformat(), room=ids["channels"][key])
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        receipts = json.loads(path.read_text()) if path.exists() else {"target": target}
        if receipts["target"] != target:
            raise ValueError("This rehearsal is already bound to another trigger or channel")
        for kind, card, png in (("entry", demo.entry, demo.image), ("exit", demo.exit, None)):
            channel = private_room(guild, ids, key)
            if kind not in receipts:
                message = await deliver(channel, card, image=png)
                receipts[kind] = message.id
                tmp = path.with_suffix(".tmp")
                tmp.write_text(json.dumps(receipts))
                tmp.replace(path)
            # Never recreate deleted cards or post the exit after a failed entry readback.
            message = await channel.fetch_message(receipts[kind])
            verify(message, guild.me.id, card, png)
            print(key, kind, "verified", message.jump_url, flush=True)


async def preview(send: bool, historical: bool = False):
    report = json.loads((RUN / "option-check.json").read_text()) if historical else None
    demo = await rehearse(*load_demo(), report=report)
    if not send:
        for card in (demo.entry, demo.exit):
            print(card.title, card.description, *[f.value for f in card.fields], sep="\n")
        print("Offline preview only. PNG bytes:", len(demo.image))
        return
    settings = Settings.load(ROOT)
    if settings.discord_guild_id != GUILD:
        raise ValueError("Unexpected guild")
    ids = load_discord_ids(settings.ids_path, GUILD)
    intents = discord.Intents.none()
    intents.guilds = True
    connector = aiohttp.TCPConnector(ssl=ssl.create_default_context(cafile=certifi.where()))
    async with discord.Client(intents=intents, connector=connector) as client:
        await client.login(settings.require_token())
        gateway = asyncio.create_task(client.connect(reconnect=False))
        try:
            await asyncio.wait_for(client.wait_until_ready(), timeout=25)
            guild = client.get_guild(GUILD)
            if guild is None:
                raise RuntimeError("Guild unavailable")
            for key in ROOMS:
                private_room(guild, ids, key)
            print("Confirmed private FLOW rooms:", len(ROOMS), flush=True)
            await publish(guild, ids, demo, RUN / "preview-receipts.json")
        finally:
            await client.close()
            await asyncio.gather(gateway, return_exceptions=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--send", action="store_true", help="Send one private rehearsal pair")
    parser.add_argument("--historical", action="store_true", help="Use validated cached prints")
    try:
        args = parser.parse_args()
        asyncio.run(preview(args.send, args.historical))
    except Exception as exc:
        sys.exit(f"Rehearsal failed ({type(exc).__name__})")
