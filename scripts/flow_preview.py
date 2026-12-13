"""Explicit one-time administrator preview. Never run by the bot or a scheduler."""

from __future__ import annotations

import argparse
import asyncio
import json
import ssl
import sys
from datetime import datetime
from pathlib import Path

import aiohttp
import certifi
import discord

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.bot import flow_cards  # noqa: E402
from app.bot.flow_chart import render_flow_chart  # noqa: E402
from app.bot.flow_delivery import (  # noqa: E402
    ROOMS,
    TRACKER,
    deliver,
    option_room,
    private_room,
    trade_card,
)
from app.bot.flow_report import backtest_card  # noqa: E402
from app.config import Settings  # noqa: E402
from app.db.bootstrap import load_discord_ids  # noqa: E402
from app.integrations.flow_quotes import SYMBOLS, contract_code  # noqa: E402
from app.services.flow import RULE, signal_data  # noqa: E402
from app.services.flow_strategy import detect  # noqa: E402
from app.services.trading_calendar import ET  # noqa: E402
from scripts.flow_backtest import DATA, load  # noqa: E402


def examples():
    report = json.loads((DATA / "report.json").read_text())
    rows = json.loads((DATA / "options.json").read_text())
    if report["winner"] != RULE or len(rows) != report["options"]["candidates"]:
        raise ValueError("Mismatched report")
    chosen = {}
    for row in reversed(rows):
        if row["result"]:
            symbol = next(s for s in SYMBOLS if row["code"].startswith("US." + s))
            chosen.setdefault(option_room(symbol), (symbol, row))
    # Reproduce even the original seven-symbol report after new ETFs are added.
    data = {s: load(s) for s in report["complete_by_symbol"] if s in SYMBOLS}
    now = datetime.fromisoformat(chosen["flow_index_options"][1]["start"]).astimezone(ET)
    cards = {
        "flow_" + fn.__name__: (fn(data, now, demo=True), None)
        for fn in (flow_cards.market, flow_cards.radar, flow_cards.research)
    }
    for key, (symbol, row) in chosen.items():
        ts = datetime.fromisoformat(row["start"]).astimezone(ET)
        bars = [b for b in data[symbol] if b.ts.date() == ts.date() and b.ts <= ts]
        signal = detect(bars, RULE)
        if not signal or row["code"] != contract_code(
            symbol, signal.direction, signal.reference, ts.date()
        ):
            raise ValueError("Option example does not match trigger")
        code = row["code"].split(symbol)[1]
        expiry = datetime.strptime(code[:6], "%y%m%d")
        trade = dict(
            **row["result"],
            signal=signal_data(signal),
            entry_at=row["start"],
            exit_at=row["end"],
            reason=row["reason"],
            contract=f"{symbol} {expiry:%m/%d} {int(code[7:]) / 1000:g}{code[6]}",
        )
        cards[key] = (
            trade_card(trade, demo=True, closed=True),
            render_flow_chart(symbol, bars, signal),
        )
    cards["flow_results"] = (backtest_card(report), None)
    if set(cards) != set(ROOMS) - {TRACKER}:
        raise ValueError("Incomplete preview")
    return report["end"], cards


async def preview(send: bool):
    settings = Settings.load(ROOT)
    if settings.discord_guild_id != 1543309921066684567:
        raise ValueError("Unexpected guild")
    ids = load_discord_ids(settings.ids_path, settings.discord_guild_id)
    day, cards = examples()
    path = DATA / f"preview-{day}.json"
    receipts = json.loads(path.read_text()) if path.exists() else {}
    intents = discord.Intents.none()
    intents.guilds = True
    connector = aiohttp.TCPConnector(ssl=ssl.create_default_context(cafile=certifi.where()))
    async with discord.Client(intents=intents, connector=connector) as client:
        await client.login(settings.require_token())
        task = asyncio.create_task(client.connect(reconnect=False))
        try:
            await asyncio.wait_for(client.wait_until_ready(), timeout=25)
            guild = client.get_guild(settings.discord_guild_id)
            if not guild:
                raise RuntimeError("Guild not found")
            for key in cards:
                channel = private_room(guild, ids, key)
                card, image = cards[key]
                print(key, "private", card.title, len(card), len(image or b""), flush=True)
                if len(card) > 6000 or any(len(f.value) > 1024 for f in card.fields):
                    raise ValueError("Embed limit")
                if not send:
                    print(card.description, *[f.value for f in card.fields], sep="\n")
            if not send:
                return
            for key, (card, image) in cards.items():
                channel = private_room(guild, ids, key)
                if key not in receipts:
                    message = await deliver(channel, card, image=image)
                    receipts[key] = message.id
                    tmp = path.with_suffix(".tmp")
                    tmp.write_text(json.dumps(receipts))
                    tmp.replace(path)
                message = await channel.fetch_message(receipts[key])
                if (
                    message.author.id != client.user.id
                    or len(message.embeds) != 1
                    or message.embeds[0].title != card.title
                    or [f.value for f in message.embeds[0].fields] != [f.value for f in card.fields]
                    or (image and not message.embeds[0].image.url)
                ):
                    raise ValueError("Preview verification failed")
                print(key, "verified", message.jump_url, flush=True)
        finally:
            await client.close()
            await asyncio.gather(task, return_exceptions=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--send", action="store_true")
    asyncio.run(preview(parser.parse_args().send))
