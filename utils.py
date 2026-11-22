import asyncio
import os
import re
import time
from datetime import datetime, timezone
from io import BytesIO

import aiohttp
import discord

PLACE_RE = re.compile(r"roblox\.com/(?:[a-z]{2}/)?games/(\d+)")

MAX_LOG_IMAGES = 20
STATS_THUMBNAILS = 4  # game thumbnails shown on /stats: 0 = none, 1 = one big image, 2-4 = image grid
GALLERY_LIMIT = 10  # Discord allows max 10 items per media gallery
MAX_FILES_PER_MESSAGE = 10  # Discord allows max 10 attachments per message
SEPARATOR_WIDTH = 120  # wide neon divider between joined images

IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp")

SOCIAL_EMOJIS = {
    "discord": "💬",
    "youtube": "▶️",
    "twitter": "🐦",
    "facebook": "📘",
    "twitch": "🟣",
    "guilded": "🛡️",
}

# Custom emojis used on the /log + feed buttons. key -> (emoji name, fallback if not found).
# The bot looks them up by name (case-insensitive) among the emojis of every server it is in
# AND its own application emojis (Developer Portal > your app > Emojis).
EMOJI_SPEC = {
    "discord": (("DISCORD",), "💬"),
    "roblox": (("ROBLOX",), "🎮"),
}
_EMOJIS = {}

# discord.gg/abc, discord.com/invite/abc, discordapp.com/invite/abc (with or without https://)
DISCORD_RE = re.compile(
    r"(?:https?://)?(?:www\.)?(?:discord\.gg|discord(?:app)?\.com/invite)/([A-Za-z0-9-]{2,32})",
    re.I,
)


class GameStatsError(Exception):
    pass


def is_image(att) -> bool:
    return (att.content_type or "").startswith("image/") or att.filename.lower().endswith(IMAGE_EXTS)


# ---------------------------------------------------------------- helpers

LAST_WARNINGS = []  # recent problems from optional lookups, shown by /feedscan

CACHE_TTL = 60  # seconds: repeated lookups of the same game reuse the result
_CACHE = {}
_GROUP_CACHE = {}  # group id -> (time, info), groups rarely change
GROUP_TTL = 24 * 3600  # group info, social links and owner bios are cached for 24 hours


class RateLimited(GameStatsError):
    pass


def _warn(msg: str):
    print(msg)
    LAST_WARNINGS.append(msg)
    del LAST_WARNINGS[:-50]


def _cache_get(key):
    hit = _CACHE.get(key)
    if hit and time.monotonic() - hit[0] < CACHE_TTL:
        return hit[1]
    return None


def _cache_put(key, value):
    now = time.monotonic()
    if len(_CACHE) >= 200:
        for k in [k for k, (t, _) in _CACHE.items() if now - t >= CACHE_TTL]:
            del _CACHE[k]
        if len(_CACHE) >= 200:
            _CACHE.clear()
    _CACHE[key] = (now, value)


def _retry_after(resp) -> float:
    try:
        return max(1.0, float(resp.headers.get("Retry-After", 3)))
    except (TypeError, ValueError):
        return 3.0


class _Gate:
    """Adaptive pacing for one Roblox API: speeds up while requests succeed, backs off after a 429.
    This replaces fixed sleeps, so the bot runs as fast as Roblox currently allows."""

    def __init__(self, base: float, floor: float, ceiling: float):
        self.interval = base
        self.floor = floor
        self.ceiling = ceiling
        self._next = 0.0
        self._streak = 0
        self._last_limited = 0.0

    async def wait(self):
        now = time.monotonic()
        start = max(now, self._next)  # reserve a slot (no await between read and write, so no race)
        self._next = start + self.interval
        if start > now:
            await asyncio.sleep(start - now)

    def ok(self):
        self._streak += 1
        if self._streak >= 15:  # 15 good requests in a row: go a bit faster
            self._streak = 0
            self.interval = max(self.floor, self.interval * 0.85)

    def limited(self, wait: float):
        self._streak = 0
        now = time.monotonic()
        if now - self._last_limited > 3:  # parallel requests share one 429; slow down once, not N times
            self.interval = min(self.ceiling, self.interval * 1.7)
        self._last_limited = now
        self._next = max(self._next, now + wait)


# name -> (start interval, fastest, slowest) in seconds between requests
_GATES = {
    "explore": _Gate(0.25, 0.12, 6),
    "search": _Gate(0.8, 0.5, 20),
    "games": _Gate(0.15, 0.06, 4),
    "thumbs": _Gate(0.2, 0.1, 4),
    "groups": _Gate(0.3, 0.15, 6),
    "users": _Gate(0.3, 0.15, 6),
    "other": _Gate(0.3, 0.15, 6),
}


def _gate_for(url: str) -> _Gate:
    if "explore-api" in url:
        return _GATES["explore"]
    if "search-api" in url:
        return _GATES["search"]
    for name in ("games", "thumbnails", "groups", "users"):
        if f"//{name}.roblox.com" in url:
            return _GATES["thumbs" if name == "thumbnails" else name]
    return _GATES["other"]


def gate_report() -> str:
    """Current pacing per API, shown by /feedscan."""
    return ", ".join(f"{k} {g.interval:.2f}s" for k, g in _GATES.items() if k != "other")


async def _request(session, url, params=None, headers=None):
    """GET json, paced per API by an adaptive gate. On HTTP 429 the gate slows down, honours
    Retry-After (up to 15s) and the request is retried up to twice."""
    global LAST_429, RATE_LIMIT_COUNT
    gate = _gate_for(url)
    for attempt in (1, 2, 3):
        await gate.wait()
        async with session.get(url, params=params, headers=headers) as r:
            if r.status == 429:
                LAST_429 = time.monotonic()
                RATE_LIMIT_COUNT += 1
                wait = _retry_after(r)
                gate.limited(wait)  # the next gate.wait() sleeps through the Retry-After
                if attempt < 3 and wait <= 15:
                    continue
                raise RateLimited(f"Roblox is rate limiting me, try again in about {int(wait)}s.")
            r.raise_for_status()
            gate.ok()
            return await r.json()


async def _get_json(session, url, **params):
    return await _request(session, url, params=params or None)


async def _safe_json(session, url, label, headers=None):
    """Optional lookups must never break a command: return {} on any failure."""
    try:
        return await _request(session, url, headers=headers)
    except RateLimited as e:
        _warn(f"[{label}] {e}")
    except aiohttp.ClientResponseError as e:
        _warn(f"[{label}] HTTP {e.status}")
    except Exception as e:
        _warn(f"[{label}] failed: {e}")
    return {}


ROBLOX_WARNING_PREFIX = (
    "_|WARNING:-DO-NOT-SHARE-THIS.--Sharing-this-will-allow-someone-to-log-in-as-you-"
    "and-to-steal-your-ROBUX-and-items.|_"
)


def _roblox_cookie():
    """ROBLOX_COOKIE env var, or else the contents of roblox_cookie.txt next to this file.

    Forgiving about pasting: strips quotes, spaces and line breaks, drops a leading
    '.ROBLOSECURITY=' and adds Roblox's '_|WARNING...|_' prefix if it was left off.
    """
    cookie = os.getenv("ROBLOX_COOKIE")
    if not cookie:
        try:
            path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "roblox_cookie.txt")
            with open(path) as f:
                cookie = f.read()
        except OSError:
            return None
    cookie = re.sub(r"\s+", "", cookie or "").strip("\"'")
    if cookie.upper().startswith(".ROBLOSECURITY="):
        cookie = cookie.split("=", 1)[1]
    cookie = cookie.rstrip(";")
    if not cookie:
        return None
    if not cookie.startswith("_|WARNING") and "|_" not in cookie:
        cookie = ROBLOX_WARNING_PREFIX + cookie
    return cookie


async def _get_social_links(session, universe_id):
    # Social links are optional, so never let a failure here break a command.
    # Roblox may require a logged-in session for this endpoint (401 otherwise).
    cookie = _roblox_cookie()
    headers = {"Cookie": f".ROBLOSECURITY={cookie}"} if cookie else {}
    url = f"https://games.roblox.com/v1/games/{universe_id}/social-links/list"
    try:
        return await _request(session, url, headers=headers)
    except aiohttp.ClientResponseError as e:
        print(f"[social-links] HTTP {e.status} (401 = needs ROBLOX_COOKIE)")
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


def _short(name: str, limit: int = 25) -> str:
    """Keeps long owner names from blowing up a button."""
    name = (name or "").strip()
    return name if len(name) <= limit else name[: limit - 1].rstrip() + "…"


# ----------------------------------------------------------------- emojis

async def load_emojis(bot):
    """Finds the DISCORD / ROBLOX / X emojis by name. Safe to call many times."""
    pool = list(bot.emojis)  # emojis from the servers the bot is in
    try:
        pool += await bot.fetch_application_emojis()  # emojis uploaded to the bot itself
    except Exception as e:
        print(f"[emoji] couldn't read application emojis: {e}")
    by_name = {}
    for e in pool:
        by_name.setdefault(e.name.lower(), e)
    for key, (names, _fallback) in EMOJI_SPEC.items():
        e = next((by_name[n.lower()] for n in names if n.lower() in by_name), None)
        if e:
            _EMOJIS[key] = discord.PartialEmoji(name=e.name, id=e.id, animated=getattr(e, "animated", False))
    missing = [EMOJI_SPEC[k][0][0] for k in EMOJI_SPEC if k not in _EMOJIS]
    if missing:
        print(f"[emoji] not found: {', '.join(missing)} (using plain emojis instead)")


def get_emoji(key: str):
    """The custom emoji if the bot can see it, otherwise a normal unicode emoji."""
    return _EMOJIS.get(key) or EMOJI_SPEC[key][1]


# ------------------------------------------------------------ social links

_SOCIAL_CACHE = {}  # ("game"|"group", id) -> (time, entries)
_warned_no_cookie = False
LAST_429 = 0.0  # monotonic time of the last "too many requests" answer from Roblox
RATE_LIMIT_COUNT = 0  # how many 429s so far (lets callers tell if THEIR requests got limited)


def recently_rate_limited(seconds: float = 20) -> bool:
    return time.monotonic() - LAST_429 < seconds


async def check_cookie():
    """Startup self-test: prints whether the Roblox cookie is loaded and accepted."""
    cookie = _roblox_cookie()
    if not cookie:
        print("[cookie] NOT FOUND. Set ROBLOX_COOKIE or create roblox_cookie.txt next to main.py")
        return
    print(f"[cookie] loaded ({len(cookie)} characters; a full cookie is roughly 750+)")
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
            async with session.get(
                "https://users.roblox.com/v1/users/authenticated",
                headers={"Cookie": f".ROBLOSECURITY={cookie}"},
            ) as r:
                if r.status == 200:
                    me = await r.json()
                    print(f"[cookie] OK, logged in as {me.get('name')}")
                else:
                    print(f"[cookie] REJECTED by Roblox (HTTP {r.status}). Get a fresh cookie, and don't log out of that account.")
    except Exception as e:
        print(f"[cookie] couldn't test it: {e}")


def _ensure_scheme(url: str) -> str:
    url = (url or "").strip()
    return url if url.lower().startswith(("http://", "https://")) else f"https://{url}"


def _norm_discord(url: str):
    """Any Discord invite form -> https://discord.gg/<code>, or None if it isn't an invite."""
    m = DISCORD_RE.search(url or "")
    return f"https://discord.gg/{m.group(1)}" if m else None


def _add_unique(bucket: list, url: str, tag: str):
    """bucket holds (url, tag) pairs, tag = Game / Group / Owner. First source wins."""
    if url and url.lower() not in {u.lower() for u, _ in bucket}:
        bucket.append((url, tag))


def _add_socials(entries, discord_urls: list, tag: str):
    """Picks the Discord links out of Roblox social-link entries ({'type','url','title'})."""
    for link in entries or []:
        raw = (link.get("url") or "").strip()
        if not raw:
            continue
        kind = (link.get("type") or "").lower()
        invite = _norm_discord(raw)
        if invite:
            _add_unique(discord_urls, invite, tag)
        elif kind == "discord":
            _add_unique(discord_urls, _ensure_scheme(raw), tag)


async def _social_entries(session, kind: str, ident) -> list:
    """Social links of a game (needs ROBLOX_COOKIE) or a group (public). Cached for 24 hours."""
    global _warned_no_cookie
    key = (kind, ident)
    hit = _SOCIAL_CACHE.get(key)
    if hit and time.monotonic() - hit[0] < GROUP_TTL:
        return hit[1]

    cookie = _roblox_cookie()
    headers = {"Cookie": f".ROBLOSECURITY={cookie}"} if cookie else None
    if not cookie:  # Roblox answers 401 to anonymous requests (games AND groups), so don't even try
        if not _warned_no_cookie:
            _warned_no_cookie = True
            _warn("[socials] skipped: set ROBLOX_COOKIE to read game/group social links")
        return []
    if kind == "game":
        url = f"https://games.roblox.com/v1/games/{ident}/social-links/list"
        label = "game-socials (401 = bad/expired ROBLOX_COOKIE)"
    else:
        url = f"https://groups.roblox.com/v1/groups/{ident}/social-links"
        label = "group-socials (401 = bad/expired ROBLOX_COOKIE)"

    data = await _safe_json(session, url, label, headers=headers)
    if not data:  # failed lookup: don't cache, try again next time
        return []
    entries = data.get("data") or []
    print(f"[socials] {kind} {ident}: {[e.get('type') for e in entries] or 'no links set'}")
    if len(_SOCIAL_CACHE) >= 5000:
        _SOCIAL_CACHE.clear()
    _SOCIAL_CACHE[key] = (time.monotonic(), entries)
    return entries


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


# ------------------------------------------------------ group / owner

_BIO_CACHE = {}  # user id -> (time, bio)


async def _user_bio(session, user_id) -> str:
    hit = _BIO_CACHE.get(user_id)
    if hit and time.monotonic() - hit[0] < GROUP_TTL:
        return hit[1]
    info = await _safe_json(session, f"https://users.roblox.com/v1/users/{user_id}", "user-bio")
    bio = info.get("description") or ""
    if info:
        if len(_BIO_CACHE) >= 5000:
            _BIO_CACHE.clear()
        _BIO_CACHE[user_id] = (time.monotonic(), bio)
    return bio


async def _collect_links(session, game: dict, quick: bool = False) -> dict:
    """Finds the Roblox group, plus Discord links as (url, tag) pairs (tag = Game / Group / Owner).

    Sources, cheapest first:
      game description (free) -> game social links (cookie) -> group social links (cookie)
      -> group description -> owner's profile bio
    quick=True stops at the first Discord found (used to decide if a game is worth posting);
    quick=False collects them all (used for the post itself; everything is cached, so it is cheap).
    """
    creator = game.get("creator") or {}
    creator_id = creator.get("id")
    is_group = bool(creator_id) and creator.get("type") == "Group"
    discord_urls = []
    group = owner = None
    owner_id = None

    if is_group:
        group = {
            "name": creator.get("name") or "Group",
            "url": f"https://www.roblox.com/communities/{creator_id}",
        }
    elif creator_id:  # a user made the game, so they are the owner
        owner_id = creator_id
        owner = {
            "name": creator.get("name") or "Owner",
            "url": f"https://www.roblox.com/users/{creator_id}/profile",
        }

    def add_text(text, tag):
        for m in DISCORD_RE.finditer(text or ""):
            _add_unique(discord_urls, f"https://discord.gg/{m.group(1)}", tag)

    def result():
        return {"group": group, "owner": owner, "discord": discord_urls}

    add_text(game.get("description"), "Game")
    if quick and discord_urls:
        return result()

    if game.get("id"):
        _add_socials(await _social_entries(session, "game", game["id"]), discord_urls, "Game")
        if quick and discord_urls:
            return result()

    if is_group:
        _add_socials(await _social_entries(session, "group", creator_id), discord_urls, "Group")
        if quick and discord_urls:
            return result()

        hit = _GROUP_CACHE.get(creator_id)
        if hit and time.monotonic() - hit[0] < GROUP_TTL:
            info = hit[1]
        else:
            info = await _safe_json(session, f"https://groups.roblox.com/v1/groups/{creator_id}", "group")
            if info:
                _GROUP_CACHE[creator_id] = (time.monotonic(), info)
        group["name"] = info.get("name") or group["name"]
        owner_info = info.get("owner") or {}
        if owner_info.get("userId"):
            owner_id = owner_info["userId"]
            owner = {
                "name": owner_info.get("username") or owner_info.get("displayName") or "Owner",
                "url": f"https://www.roblox.com/users/{owner_id}/profile",
            }
        add_text(info.get("description"), "Group")
        if quick and discord_urls:
            return result()

    if owner_id:
        add_text(await _user_bio(session, owner_id), "Owner")

    return result()


# ------------------------------------------------------- shared fetching

async def fetch_game_data(link: str, with_socials: bool = False, with_links: bool = False) -> dict:
    match = PLACE_RE.search(link)
    if not match:
        raise GameStatsError("That doesn't look like a valid Roblox game link.")
    place_id = match.group(1)
    need_socials = with_socials
    cache_key = (place_id, need_socials, with_links)
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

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
                links = await _collect_links(session, game)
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

    result = {
        "universe_id": universe_id,
        "game": game,
        "up": up,
        "down": down,
        "ratio": ratio,
        "icon": icon,
        "socials": socials,
        "links": links,
    }
    _cache_put(cache_key, result)
    return result


async def fetch_thumbnails(universe_id, count: int = 4) -> list:
    """Game screenshots/thumbnails as image URLs (empty list if unavailable)."""
    cache_key = ("thumbs", universe_id, count)
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached
    url = (
        "https://thumbnails.roblox.com/v1/games/multiget/thumbnails"
        f"?universeIds={universe_id}&countPerUniverse={count}&defaults=true"
        "&size=768x432&format=Png&isCircular=false"
    )
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
            data = await _safe_json(session, url, "thumbnails")
    except Exception:
        return []
    urls = []
    for entry in data.get("data", []):
        for t in entry.get("thumbnails", []):
            if t.get("imageUrl") and t.get("state", "Completed") == "Completed":
                urls.append(t["imageUrl"])
    if urls:
        _cache_put(cache_key, urls[:count])
    return urls[:count]


async def build_game_data_batch(session, games: list, links_map: dict = None) -> dict:
    """universeId -> data dict (same shape /log uses, plus "thumbs") for many games at once.
    One request each for votes, icons and thumbnails covers every game."""
    ids = ",".join(str(g["id"]) for g in games)
    votes, icons, thumbs = await asyncio.gather(
        _safe_json(session, f"https://games.roblox.com/v1/games/votes?universeIds={ids}", "votes"),
        _safe_json(session, f"https://thumbnails.roblox.com/v1/games/icons?universeIds={ids}&size=512x512&format=Png", "icons"),
        _safe_json(
            session,
            "https://thumbnails.roblox.com/v1/games/multiget/thumbnails"
            f"?universeIds={ids}&countPerUniverse=4&defaults=true&size=768x432&format=Png&isCircular=false",
            "thumbnails",
        ),
    )
    vote_map = {v["id"]: v for v in votes.get("data", []) if "id" in v}
    icon_map = {i["targetId"]: i["imageUrl"] for i in icons.get("data", []) if i.get("imageUrl") and "targetId" in i}
    thumb_map = {}
    for entry in thumbs.get("data", []):
        urls = [
            t["imageUrl"]
            for t in entry.get("thumbnails", [])
            if t.get("imageUrl") and t.get("state", "Completed") == "Completed"
        ]
        thumb_map[entry.get("universeId")] = urls[:4]

    out = {}
    for g in games:
        uid = g["id"]
        links = (links_map or {}).get(uid) or await _collect_links(session, g)  # lookups are cached for an hour
        up = vote_map.get(uid, {}).get("upVotes", 0)
        down = vote_map.get(uid, {}).get("downVotes", 0)
        total = up + down
        out[uid] = {
            "universe_id": uid,
            "game": g,
            "up": up,
            "down": down,
            "ratio": f"{up / total * 100:.1f}%" if total else "N/A",
            "icon": icon_map.get(uid),
            "socials": {"data": []},
            "links": links,
            "thumbs": thumb_map.get(uid, []),
        }
    return out


# ------------------------------------------------------------------ /stats

async def get_game_stats(link: str):
    """Returns (embeds, view). The view is empty if the game has no social links."""
    data = await fetch_game_data(link, with_socials=True)
    game, up, down = data["game"], data["up"], data["down"]
    thumbs = await fetch_thumbnails(data["universe_id"], STATS_THUMBNAILS) if STATS_THUMBNAILS > 0 else []

    price = game.get("price")
    game_url = f"https://www.roblox.com/games/{game['rootPlaceId']}"
    embed = discord.Embed(
        title=game["name"],
        url=game_url,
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

    # Embeds that share the same url are shown by Discord as ONE embed with an image grid
    embeds = [embed]
    if thumbs:
        embed.set_image(url=thumbs[0])
        for t in thumbs[1:4]:
            embeds.append(discord.Embed(url=game_url, color=discord.Color.blurple()).set_image(url=t))

    return embeds, _build_view(data["socials"])


# -------------------------------------------------------------------- /log

class GameLogView(discord.ui.LayoutView):
    """Components V2 layout: info container, stats container, images, Roblox links."""

    def __init__(self, data: dict, image_names: list, image_urls: list = None):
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
        media = [f"attachment://{n}" for n in image_names] + list(image_urls or [])
        if media:
            images = discord.ui.Container()
            for i in range(0, len(media), GALLERY_LIMIT):
                chunk = media[i : i + GALLERY_LIMIT]
                images.add_item(discord.ui.MediaGallery(*[discord.MediaGalleryItem(m) for m in chunk]))
            self.add_item(images)

        # Container 4, row 1: ROBLOX [Game] | ROBLOX [Group]
        # Row 2 (only if found): DISCORD [Game] | DISCORD [Group] | DISCORD [Owner]
        def link_button(label, url, emoji_key):
            return discord.ui.Button(
                style=discord.ButtonStyle.link, label=label, url=url, emoji=get_emoji(emoji_key)
            )

        roblox_row = [link_button("ROBLOX [Game]", game_url, "roblox")]
        if links.get("group"):
            roblox_row.append(link_button("ROBLOX [Group]", links["group"]["url"], "roblox"))

        social_row = []
        discords = links.get("discord") or []
        for url, tag in discords[:5]:
            social_row.append(link_button(f"DISCORD [{tag}]", url, "discord"))

        rows = [discord.ui.ActionRow(*roblox_row)]
        if social_row:
            rows.append(discord.ui.ActionRow(*social_row))
        self.add_item(discord.ui.Container(*rows))


def _separator(height: int):
    """Wide black band with glowing white neon edges, so joined images can't be mixed up."""
    from PIL import Image, ImageChops, ImageDraw, ImageFilter

    w = SEPARATOR_WIDTH
    band = Image.new("RGB", (w, height), (0, 0, 0))
    draw = ImageDraw.Draw(band)
    for cx in (22, w - 23):
        draw.rectangle([cx - 7, 0, cx + 7, height], fill=(255, 255, 255))
    glow = band.filter(ImageFilter.GaussianBlur(12))
    return ImageChops.lighter(band, glow)  # crisp white lines plus a soft glow around them


def _merge_images(blobs: list) -> bytes:
    """Stitch images side by side with neon separators into one JPEG (runs in a thread)."""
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
    width = sum(im.width for im in resized) + SEPARATOR_WIDTH * (len(resized) - 1)
    canvas = Image.new("RGB", (width, height), (0, 0, 0))
    sep = _separator(height)
    x = 0
    for i, im in enumerate(resized):
        canvas.paste(im, (x, 0))
        x += im.width
        if i < len(resized) - 1:
            canvas.paste(sep, (x, 0))
            x += SEPARATOR_WIDTH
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
    in a single message (11 images -> 1 pair, 15 -> 5 pairs, 20 -> 10 pairs).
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
