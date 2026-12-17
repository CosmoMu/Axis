"""Render one 10:00 historical brief. Optional delivery only to the owner test room."""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import ssl
from datetime import date, datetime, time
from io import BytesIO
from pathlib import Path

import aiohttp
import certifi
import discord

from app.bot.flow_opening import opening_card, opening_chart
from app.config import Settings
from app.db.bootstrap import load_discord_ids
from app.services.flow_opening import opening_snapshot, previous_session
from app.services.flow_strategy import Bar, _sessions
from app.services.flow_universe import ACTIVE_ETFS
from app.services.trading_calendar import ET

ROOT = Path(__file__).resolve().parents[1]
GUILD = 1543309921066684567


def replay(directory: Path, day: date) -> dict:
    cuts = {}
    prior = previous_session(day)
    at = datetime.combine(day, time(10), ET)
    for symbol in ACTIVE_ETFS:
        with (directory / f"{symbol}.csv").open() as stream:
            series = [
                Bar(
                    datetime.fromisoformat(row["time"]).astimezone(ET),
                    *(float(row[k]) for k in ("open", "high", "low", "close", "volume")),
                )
                for row in csv.DictReader(stream)
                if row["time"][:10] in (str(prior), str(day))
            ]
        sessions = _sessions(series, complete=True)
        result = opening_snapshot(sessions[day], sessions[prior], at)
        if not result or result["asof"] != at.isoformat() or len(result["bars"]) != 6:
            raise ValueError(f"Invalid completed session for {symbol}")
        cuts[symbol] = result
    return cuts


async def preview(directory: Path, day: date, send: bool):
    snapshots = replay(directory, day)
    card = opening_card(snapshots, replay=True)
    png = opening_chart(snapshots, replay=True)
    output = ROOT / "var" / "flow" / "opening-preview"
    output.mkdir(exist_ok=True, parents=True)
    (output / f"{day}.png").write_bytes(png)
    (output / f"{day}.json").write_text(json.dumps(card.to_dict(), ensure_ascii=False, indent=2))
    print(card.description, *[f"{f.name}\n{f.value}" for f in card.fields], sep="\n")
    if not send:
        return
    cfg = Settings.load(ROOT)
    if cfg.discord_guild_id != GUILD:
        raise ValueError("Unexpected guild")
    ids = load_discord_ids(cfg.ids_path, GUILD)
    connector = aiohttp.TCPConnector(ssl=ssl.create_default_context(cafile=certifi.where()))
    async with discord.Client(intents=discord.Intents.none(), connector=connector) as client:
        await client.login(cfg.require_token())
        guild = await client.fetch_guild(GUILD)
        room = next(
            c for c in await guild.fetch_channels() if c.id == ids["channels"]["card_testing"]
        )
        if (
            not isinstance(room, discord.TextChannel)
            or room.name != "🧪・卡片测试"
            or room.category_id != ids["categories"]["manager"]
            or room.guild.id != GUILD
            or any(
                room.permissions_for(role).view_channel
                for role in guild.roles
                if role.id != ids["roles"]["bot"]
                and not (role.id == ids["roles"]["manager"] and role.permissions.administrator)
            )
            or any(
                perm.view_channel
                and target.id not in (ids["roles"]["bot"], guild.owner_id, client.user.id)
                for target, perm in room.overwrites.items()
            )
        ):
            raise PermissionError("The configured testing room is not private")
        record = output / f"{day}.receipt"
        if record.exists():
            message = await room.fetch_message(int(record.read_text()))
            if (
                message.author.id != client.user.id
                or len(message.embeds) != 1
                or message.embeds[0].description != card.description
                or message.embeds[0].title != card.title
            ):
                raise ValueError("Cannot replace an unrelated preview")
            if [(f.name, f.value) for f in message.embeds[0].fields] != [
                (f.name, f.value) for f in card.fields
            ]:
                message = await message.edit(
                    embed=card,
                    attachments=[discord.File(BytesIO(png), filename="opening.png")],
                    allowed_mentions=discord.AllowedMentions.none(),
                )
        else:
            message = None
            async for item in room.history(limit=50):
                if (
                    item.author.id == client.user.id
                    and item.embeds
                    and item.embeds[0].title == card.title
                    and item.embeds[0].description == card.description
                ):
                    message = item
                    break
            if not message:
                message = await room.send(
                    embed=card,
                    file=discord.File(BytesIO(png), filename="opening.png"),
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            record.write_text(str(message.id))
        check = await room.fetch_message(message.id)
        if (
            check.author.id != client.user.id
            or len(check.embeds) != 1
            or check.embeds[0].title != card.title
            or check.embeds[0].description != card.description
            or [(f.name, f.value) for f in check.embeds[0].fields]
            != [(f.name, f.value) for f in card.fields]
            or not check.embeds[0].image.url
        ):
            raise ValueError("Testing room receipt mismatch")
        print("verified", check.jump_url)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--day", type=date.fromisoformat, required=True)
    parser.add_argument("--data", type=Path, default=ROOT / "var" / "flow")
    parser.add_argument("--send", action="store_true")
    args = parser.parse_args()
    try:
        asyncio.run(preview(args.data, args.day, args.send))
    except Exception as exc:
        raise SystemExit(f"Opening preview failed: {type(exc).__name__}") from None
