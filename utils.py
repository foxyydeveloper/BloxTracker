import asyncio
import os
import re
from datetime import datetime, timezone

import aiohttp
import discord

PLACE_RE = re.compile(r"roblox\.com/(?:[a-z]{2}/)?games/(\d+)")

SOCIAL_EMOJIS = {
    "discord": "💬",
    "youtube": "▶️",
    "twitter": "🐦",
    "facebook": "📘",
    "twitch": "🟣",
    "guilded": "🛡️",
}


class GameStatsError(Exception):
    pass


async def _get_json(session, url, **params):
    async with session.get(url, params=params) as r:
        r.raise_for_status()
        return await r.json()


async def _get_social_links(session, universe_id):
    # Social links are optional, so never let a failure here break /stats.
    # Roblox may require a logged-in session for this endpoint (401 otherwise).
    cookie = os.getenv("ROBLOX_COOKIE")
    headers = {"Cookie": f".ROBLOSECURITY={cookie}"} if cookie else {}
    url = f"https://games.roblox.com/v1/games/{universe_id}/social-links/list"
    try:
        async with session.get(url, headers=headers) as r:
            if r.status != 200:
                print(f"[social-links] HTTP {r.status} (401 = needs ROBLOX_COOKIE)")
                return {"data": []}
            return await r.json()
    except Exception as e:
        print(f"[social-links] failed: {e}")
        return {"data": []}


def _ts(iso: str) -> str:
    iso = re.sub(r"\.\d+", "", iso).replace("Z", "+00:00")
    dt = datetime.fromisoformat(iso).astimezone(timezone.utc)
    return f"<t:{int(dt.timestamp())}:D>"


def _build_view(socials: dict) -> discord.ui.View:
    view = discord.ui.View()
    for link in socials.get("data", [])[:25]:  # Discord allows max 25 buttons
        url = link.get("url")
        if not url:
            continue
        kind = link.get("type") or "Link"
        label = (link.get("title") or kind)[:80]
        view.add_item(
            discord.ui.Button(
                style=discord.ButtonStyle.link,
                label=label,
                url=url,
                emoji=SOCIAL_EMOJIS.get(kind.lower(), "🔗"),
            )
        )
    return view


async def get_game_stats(link: str):
    """Returns (embed, view). The view is empty if the game has no social links."""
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

            details, votes, icons, socials = await asyncio.gather(
                _get_json(session, "https://games.roblox.com/v1/games", universeIds=universe_id),
                _get_json(session, "https://games.roblox.com/v1/games/votes", universeIds=universe_id),
                _get_json(
                    session,
                    "https://thumbnails.roblox.com/v1/games/icons",
                    universeIds=universe_id,
                    size="512x512",
                    format="Png",
                ),
                _get_social_links(session, universe_id),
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
    genre = game.get("genre_l1") or game.get("genre") or "N/A"
    subgenre = game.get("genre_l2")
    genre_text = f"{genre} / {subgenre}" if subgenre else genre
    embed = discord.Embed(
        title=game["name"],
        url=f"https://www.roblox.com/games/{game['rootPlaceId']}",
        color=discord.Color.blurple(),
    )
    if icons.get("data") and icons["data"][0].get("imageUrl"):
        embed.set_thumbnail(url=icons["data"][0]["imageUrl"])

    creator = game["creator"]
    embed.add_field(name="Creator", value=f"{creator['name']} ({creator['type']})")
    embed.add_field(name="Genre", value=genre_text)
    embed.add_field(name="Price", value=f"{price} Robux" if price else "Free")
    embed.add_field(name="Playing", value=f"{game['playing']:,}")
    embed.add_field(name="Visits", value=f"{game['visits']:,}")
    embed.add_field(name="Favorites", value=f"{game['favoritedCount']:,}")
    embed.add_field(name="Likes", value=f"👍 {up:,}  👎 {down:,}  ({ratio})")
    embed.add_field(name="Max Players", value=str(game["maxPlayers"]))
    embed.add_field(name="Created", value=_ts(game["created"]))
    embed.add_field(name="Updated", value=_ts(game["updated"]))

    return embed, _build_view(socials)
