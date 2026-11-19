import asyncio
import os
import re
from datetime import datetime, timezone
from io import BytesIO

import aiohttp
import discord

PLACE_RE = re.compile(r"roblox\.com/(?:[a-z]{2}/)?games/(\d+)")
INVITE_RE = re.compile(
    r"(?:https?://)?(?:www\.)?(?:discord(?:app)?\.com/invite|discord\.gg)/([A-Za-z0-9-]{2,32})",
    re.IGNORECASE,
)

MAX_LOG_IMAGES = 12
GALLERY_LIMIT = 10  # Discord allows max 10 items per media gallery
MAX_FILES_PER_MESSAGE = 10  # Discord allows max 10 attachments per message
MAX_DISCORD_LINKS = 6

IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp")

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


def is_image(att) -> bool:
    return (att.content_type or "").startswith("image/") or att.filename.lower().endswith(IMAGE_EXTS)


# ---------------------------------------------------------------- helpers

async def _get_json(session, url, **params):
    async with session.get(url, params=params) as r:
        r.raise_for_status()
        return await r.json()


async def _safe_json(session, url, label):
    """Optional lookups must never break a command: return {} on any failure."""
    try:
        async with session.get(url) as r:
            if r.status != 200:
                print(f"[{label}] HTTP {r.status}")
                return {}
            return await r.json()
    except Exception as e:
        print(f"[{label}] failed: {e}")
        return {}


async def _get_social_links(session, universe_id):
    # Social links are optional, so never let a failure here break a command.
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


def _label(name: str, tag: str) -> str:
    """Button label like 'Runway Studios [Group]' (Discord max is 80 chars)."""
    return f"{name[: 80 - len(tag) - 1]} {tag}"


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


# ------------------------------------------------- group / owner / discord

async def _resolve_invite(session, code):
    """Returns (alive, server_name). Unknown errors keep the link (alive=True)."""
    try:
        async with session.get(f"https://discord.com/api/v10/invites/{code}") as r:
            if r.status == 404:
                return False, None  # expired / invalid invite
            if r.status != 200:
                return True, None
            body = await r.json()
            return True, (body.get("guild") or {}).get("name")
    except Exception:
        return True, None


async def _collect_links(session, game: dict, socials: dict) -> dict:
    """Finds the group, owner and Discord invite links for a game."""
    creator = game.get("creator") or {}
    group = owner = None
    texts = [game.get("description") or ""]
    raw_discord_urls = []

    def add_social(links_json):
        for link in links_json.get("data", []):
            if (link.get("type") or "").lower() == "discord" and link.get("url"):
                raw_discord_urls.append(link["url"])

    add_social(socials)  # game social links (only available with ROBLOX_COOKIE)

    creator_id = creator.get("id")
    if creator_id and creator.get("type") == "Group":
        info, group_socials = await asyncio.gather(
            _safe_json(session, f"https://groups.roblox.com/v1/groups/{creator_id}", "group"),
            _safe_json(session, f"https://groups.roblox.com/v1/groups/{creator_id}/social-links", "group-social-links"),
        )
        group = {
            "name": info.get("name") or creator.get("name") or "Group",
            "url": f"https://www.roblox.com/communities/{creator_id}",
        }
        owner_info = info.get("owner") or {}
        if owner_info.get("userId"):
            owner = {
                "name": owner_info.get("username") or owner_info.get("displayName") or "Owner",
                "url": f"https://www.roblox.com/users/{owner_info['userId']}/profile",
            }
        texts.append(info.get("description") or "")
        add_social(group_socials)
    elif creator_id:
        # A user made the game, so they are the owner
        owner = {
            "name": creator.get("name") or "Owner",
            "url": f"https://www.roblox.com/users/{creator_id}/profile",
        }

    # Collect unique invites: social links first, then anything in the descriptions
    codes, extra_urls = [], []
    for url in raw_discord_urls:
        m = INVITE_RE.search(url)
        if m:
            if m.group(1) not in codes:
                codes.append(m.group(1))
        elif url not in extra_urls:
            extra_urls.append(url)
    for text in texts:
        for code in INVITE_RE.findall(text):
            if code not in codes:
                codes.append(code)
    codes = codes[:MAX_DISCORD_LINKS]

    resolved = await asyncio.gather(*(_resolve_invite(session, c) for c in codes))
    discords = []
    for code, (alive, name) in zip(codes, resolved):
        if alive:
            discords.append({"name": name or f"discord.gg/{code}", "url": f"https://discord.gg/{code}"})
    for url in extra_urls[: max(0, MAX_DISCORD_LINKS - len(discords))]:
        discords.append({"name": "Discord", "url": url})

    return {"group": group, "owner": owner, "discords": discords}


# ------------------------------------------------------- shared fetching

async def fetch_game_data(link: str, with_socials: bool = False, with_links: bool = False) -> dict:
    match = PLACE_RE.search(link)
    if not match:
        raise GameStatsError("That doesn't look like a valid Roblox game link.")
    place_id = match.group(1)
    need_socials = with_socials or with_links

    links = None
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
            if need_socials:
                tasks.append(_get_social_links(session, universe_id))
            results = await asyncio.gather(*tasks)

            details, votes, icons = results[:3]
            socials = results[3] if need_socials else {"data": []}

            if not details.get("data"):
                raise GameStatsError("I couldn't find that game.")
            game = details["data"][0]

            if with_links:
                links = await _collect_links(session, game, socials)
    except (aiohttp.ClientError, asyncio.TimeoutError):
        raise GameStatsError("Couldn't reach Roblox right now, try again later.")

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
        "links": links,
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
    """Components V2 layout: info container, stats container, images, links."""

    def __init__(self, data: dict, image_names: list):
        super().__init__()
        game = data["game"]
        links = data.get("links") or {}
        game_url = f"https://www.roblox.com/games/{game['rootPlaceId']}"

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

        # Container 4: links -> [Game] [Group] [Owner] and every [Discord] found
        def link_button(label, url):
            return discord.ui.Button(style=discord.ButtonStyle.link, label=label, url=url)

        buttons = [link_button(_label(game["name"], "[Game]"), game_url)]
        if links.get("group"):
            buttons.append(link_button(_label(links["group"]["name"], "[Group]"), links["group"]["url"]))
        if links.get("owner"):
            buttons.append(link_button(_label(links["owner"]["name"], "[Owner]"), links["owner"]["url"]))
        for d in links.get("discords", []):
            buttons.append(link_button(_label(d["name"], "[Discord]"), d["url"]))

        # An action row holds max 5 buttons
        rows = [discord.ui.ActionRow(*buttons[i : i + 5]) for i in range(0, len(buttons), 5)]
        self.add_item(discord.ui.Container(*rows))


def _merge_images(blobs: list) -> bytes:
    """Stitch images side by side into one JPEG (runs in a thread, Pillow is CPU-bound)."""
    try:
        from PIL import Image
    except ImportError:
        raise GameStatsError(
            "Posting more than 10 images needs the `Pillow` package. Add `Pillow` to requirements.txt."
        )

    imgs = [Image.open(BytesIO(b)).convert("RGB") for b in blobs]
    height = min(im.height for im in imgs)
    resized = [
        im if im.height == height else im.resize((max(1, round(im.width * height / im.height)), height), Image.LANCZOS)
        for im in imgs
    ]
    gap = 12
    width = sum(im.width for im in resized) + gap * (len(resized) - 1)
    canvas = Image.new("RGB", (width, height), (30, 31, 34))
    x = 0
    for im in resized:
        canvas.paste(im, (x, 0))
        x += im.width + gap
    if canvas.width > 4096:  # keep the file reasonable
        scale = 4096 / canvas.width
        canvas = canvas.resize((4096, max(1, round(canvas.height * scale))), Image.LANCZOS)

    out = BytesIO()
    canvas.save(out, "JPEG", quality=88)
    return out.getvalue()


async def build_game_log(data: dict, attachments: list):
    """Returns (view, files) for ONE message.

    Discord allows max 10 attachments per message. When there are more than 10
    images, the last ones are stitched together in pairs so everything still fits
    in a single message (11 images -> 1 pair, 12 images -> 2 pairs).
    """
    attachments = attachments[:MAX_LOG_IMAGES]

    for att in attachments:
        if not is_image(att):
            raise GameStatsError(f"`{att.filename}` isn't an image.")

    extra = max(0, len(attachments) - MAX_FILES_PER_MESSAGE)
    keep = len(attachments) - 2 * extra
    singles, merge_src = attachments[:keep], attachments[keep:]

    names = []
    for i, att in enumerate(singles, 1):
        ext = os.path.splitext(att.filename)[1].lower() or ".png"
        names.append(f"img{i}{ext}")
    files = list(
        await asyncio.gather(*(att.to_file(filename=n) for att, n in zip(singles, names)))
    )

    for j in range(0, len(merge_src), 2):
        pair = merge_src[j : j + 2]
        blobs = await asyncio.gather(*(a.read() for a in pair))
        jpeg = await asyncio.to_thread(_merge_images, list(blobs))
        files.append(discord.File(BytesIO(jpeg), filename=f"img{len(files) + 1}.jpg"))

    names = [f.filename for f in files]
    return GameLogView(data, names), files
