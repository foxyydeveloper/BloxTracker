import asyncio
import re
from datetime import datetime, timezone

import aiohttp
import discord

PLACE_RE = re.compile(r"roblox\.com/(?:[a-z]{2}/)?games/(\d+)")


class GameStatsError(Exception):
    pass


async def _get_json(session, url, **params):
    async with session.get(url, params=params) as r:
        r.raise_for_status()
        return await r.json()


def _ts(iso: str) -> str:
    iso = re.sub(r"\.\d+", "", iso).replace("Z", "+00:00")
    dt = datetime.fromisoformat(iso).astimezone(timezone.utc)
    return f"<t:{int(dt.timestamp())}:D>"


async def get_game_stats(link: str) -> discord.Embed:
    match = PLACE_RE.search(link)
    if not match:
        raise GameStatsError("That doesn't look like a valid Roblox game link.")
    place_id = match.group(1)

    try:
        async with aiohttp.ClientSession() as session:
            universe = await _get_json(
                session, f"https://apis.roblox.com/universes/v1/places/{place_id}/universe"
            )
            universe_id = universe.get("universeId")
            if not universe_id:
                raise GameStatsError("I couldn't find that game.")

            details, votes, icons = await asyncio.gather(
                _get_json(session, "https://games.roblox.com/v1/games", universeIds=universe_id),
                _get_json(session, "https://games.roblox.com/v1/games/votes", universeIds=universe_id),
                _get_json(
                    session,
                    "https://thumbnails.roblox.com/v1/games/icons",
                    universeIds=universe_id,
                    size="512x512",
                    format="Png",
                ),
            )
    except aiohttp.ClientError:
        raise GameStatsError("Couldn't reach Roblox right now, try again later.")

    if not details.get("data"):
        raise GameStatsError("I couldn't find that game.")

    game = details["data"][0]
    up = down = 0
    if votes.get("data"):
        up = votes["data"][0]["upVotes"]
        down = votes["data"][0]["downVotes"]
    total = up + down
    ratio = f"{up / total * 100:.1f}%" if total else "N/A"

    price = game.get("price")
    embed = discord.Embed(
        title=game["name"],
        url=f"https://www.roblox.com/games/{game['rootPlaceId']}",
        color=discord.Color.blurple(),
    )
    if icons.get("data") and icons["data"][0].get("imageUrl"):
        embed.set_thumbnail(url=icons["data"][0]["imageUrl"])

    creator = game["creator"]
    embed.add_field(name="Creator", value=f"{creator['name']} ({creator['type']})")
    embed.add_field(name="Genre", value=game.get("genre") or "N/A")
    embed.add_field(name="Price", value=f"{price} Robux" if price else "Free")
    embed.add_field(name="Playing", value=f"{game['playing']:,}")
    embed.add_field(name="Visits", value=f"{game['visits']:,}")
    embed.add_field(name="Favorites", value=f"{game['favoritedCount']:,}")
    embed.add_field(name="Likes", value=f"👍 {up:,}  👎 {down:,}  ({ratio})")
    embed.add_field(name="Max Players", value=str(game["maxPlayers"]))
    embed.add_field(name="Created", value=_ts(game["created"]))
    embed.add_field(name="Updated", value=_ts(game["updated"]))
    return embed
