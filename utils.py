import asyncio
import os
import re
from datetime import datetime, timezone

import aiohttp
import discord

PLACE_RE = re.compile(r"roblox\.com/(?:[a-z]{2}/)?games/(\d+)")

MAX_LOG_IMAGES = 11
GALLERY_LIMIT = 10  # Discord allows max 10 items per media gallery
MAX_FILES_PER_MESSAGE = 10  # Discord allows max 10 attachments per message

SOCIAL_EMOJIS = {
    "discord": "💬",
    "youtube": "▶️",
    "twitter": "🐦",
    "facebook": "📘",
    "twitch": "🟣",
    "guilded": "🛡️",
}


IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp")


class GameStatsError(Exception):
    pass


def is_image(att) -> bool:
    return (att.content_type or "").startswith("image/") or att.filename.lower().endswith(IMAGE_EXTS)


# ---------------------------------------------------------------- helpers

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


def _genre_text(game: dict) -> str:
    genre = game.get("genre_l1") or game.get("genre") or "N/A"
    subgenre = game.get("genre_l2")
    return f"{genre} / {subgenre}" if subgenre else genre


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


# ------------------------------------------------------- shared fetching

async def fetch_game_data(link: str, with_socials: bool = False) -> dict:
    match = PLACE_RE.search(link)
    if not match:
        raise GameStatsError("That doesn't look like a valid Roblox game link.")
    place_id = match.group(1)

    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
            universe = await _get_json(
                session, f"https://apis.roblox.com/universes/v1/places/{place_id}/universe"
            )
            universe_id = universe.get("universeId")
            if not universe_id:
                raise GameStatsError("I couldn't find that game.")

            tasks = [
                _get_json(session, "https://games.roblox.com/v1/games", universeIds=universe_id),
                _get_json(session, "https://games.roblox.com/v1/games/votes", universeIds=universe_id),
                _get_json(
                    session,
                    "https://thumbnails.roblox.com/v1/games/icons",
                    universeIds=universe_id,
                    size="512x512",
                    format="Png",
                ),
            ]
            if with_socials:
                tasks.append(_get_social_links(session, universe_id))
            results = await asyncio.gather(*tasks)
    except (aiohttp.ClientError, asyncio.TimeoutError):
        raise GameStatsError("Couldn't reach Roblox right now, try again later.")

    details, votes, icons = results[:3]
    socials = results[3] if with_socials else {"data": []}

    if not details.get("data"):
        raise GameStatsError("I couldn't find that game.")

    game = details["data"][0]
    up = down = 0
    if votes.get("data"):
        up = votes["data"][0]["upVotes"]
        down = votes["data"][0]["downVotes"]
    total = up + down
    ratio = f"{up / total * 100:.1f}%" if total else "N/A"

    icon = None
    if icons.get("data") and icons["data"][0].get("imageUrl"):
        icon = icons["data"][0]["imageUrl"]

    return {
        "universe_id": universe_id,
        "game": game,
        "up": up,
        "down": down,
        "ratio": ratio,
        "icon": icon,
        "socials": socials,
    }


# ------------------------------------------------------------------ /stats

async def get_game_stats(link: str):
    """Returns (embed, view). The view is empty if the game has no social links."""
    data = await fetch_game_data(link, with_socials=True)
    game, up, down = data["game"], data["up"], data["down"]

    price = game.get("price")
    embed = discord.Embed(
        title=game["name"],
        url=f"https://www.roblox.com/games/{game['rootPlaceId']}",
        color=discord.Color.blurple(),
    )
    if data["icon"]:
        embed.set_thumbnail(url=data["icon"])

    creator = game["creator"]
    embed.add_field(name="Creator", value=f"{creator['name']} ({creator['type']})")
    embed.add_field(name="Genre", value=_genre_text(game))
    embed.add_field(name="Price", value=f"{price} Robux" if price else "Free")
    embed.add_field(name="Playing", value=f"{game['playing']:,}")
    embed.add_field(name="Visits", value=f"{game['visits']:,}")
    embed.add_field(name="Favorites", value=f"{game['favoritedCount']:,}")
    embed.add_field(name="Likes", value=f"👍 {up:,}  👎 {down:,}  ({data['ratio']})")
    embed.add_field(name="Max Players", value=str(game["maxPlayers"]))
    embed.add_field(name="Created", value=_ts(game["created"]))
    embed.add_field(name="Updated", value=_ts(game["updated"]))

    return embed, _build_view(data["socials"])


# -------------------------------------------------------------------- /log

class GameLogView(discord.ui.LayoutView):
    """Components V2 layout: info container, stats container, images, buttons."""

    def __init__(self, data: dict, image_names: list, show_header: bool = True, show_buttons: bool = True):
        super().__init__()
        game = data["game"]
        game_url = f"https://www.roblox.com/games/{game['rootPlaceId']}"

        if show_header:
            # Container 1: name, universe id, genre (+ icon on the right)
            header = discord.ui.TextDisplay(
                f"**{game['name']}**\n"
                f"**Universe ID**: `{data['universe_id']}`\n"
                f"**Genre**: {_genre_text(game)}"
            )
            if data["icon"]:
                top = discord.ui.Section(header, accessory=discord.ui.Thumbnail(data["icon"]))
                self.add_item(discord.ui.Container(top))
            else:
                self.add_item(discord.ui.Container(header))

            # Container 2: stats
            stats = discord.ui.TextDisplay(
                f"**Active Players:** {game['playing']:,}\n"
                f"**Total Visits:** {game['visits']:,}\n"
                f"**Favourites:** {game['favoritedCount']:,}\n"
                f"**Likes:** {data['up']:,} • **Dislikes:** {data['down']:,}\n"
                f"**Like Ratio:** {data['ratio']}\n"
                f"**Created on:** {_ts(game['created'])}\n"
                f"**Updated on:** {_ts(game['updated'])}"
            )
            self.add_item(discord.ui.Container(stats))

        # Container 3: images
        if image_names:
            images = discord.ui.Container()
            for i in range(0, len(image_names), GALLERY_LIMIT):
                chunk = image_names[i : i + GALLERY_LIMIT]
                images.add_item(
                    discord.ui.MediaGallery(
                        *[discord.MediaGalleryItem(f"attachment://{n}") for n in chunk]
                    )
                )
            self.add_item(images)

        # Container 4: game button + group/creator button
        if show_buttons:
            buttons = [
                discord.ui.Button(
                    style=discord.ButtonStyle.link,
                    label=game["name"][:80],
                    url=game_url,
                )
            ]
            creator = game.get("creator") or {}
            if creator.get("id") and creator.get("name"):
                if creator.get("type") == "Group":
                    tag = "[GROUP]"
                    creator_url = f"https://www.roblox.com/communities/{creator['id']}"
                else:
                    tag = "[USER]"
                    creator_url = f"https://www.roblox.com/users/{creator['id']}/profile"
                label = f"{creator['name'][: 80 - len(tag) - 1]} {tag}"
                buttons.append(
                    discord.ui.Button(
                        style=discord.ButtonStyle.link,
                        label=label,
                        url=creator_url,
                    )
                )
            self.add_item(discord.ui.Container(discord.ui.ActionRow(*buttons)))


async def build_game_log(data: dict, attachments: list):
    """Returns a list of (view, files) messages to send in order.

    Discord allows max 10 attachments per message, so with 11 images the log is
    split: message 1 = info + stats + first 10 images, message 2 = the rest + buttons.
    """
    attachments = attachments[:MAX_LOG_IMAGES]

    for att in attachments:
        if not is_image(att):
            raise GameStatsError(f"`{att.filename}` isn't an image.")

    names = []
    for i, att in enumerate(attachments, 1):
        ext = os.path.splitext(att.filename)[1].lower() or ".png"
        names.append(f"img{i}{ext}")
    files = list(
        await asyncio.gather(*(att.to_file(filename=n) for att, n in zip(attachments, names)))
    )

    if len(names) <= MAX_FILES_PER_MESSAGE:
        return [(GameLogView(data, names), files)]

    n = MAX_FILES_PER_MESSAGE
    return [
        (GameLogView(data, names[:n], show_buttons=False), files[:n]),
        (GameLogView(data, names[n:], show_header=False), files[n:]),
    ]
