"""Roblox lookups and Discord layouts shared by the slash commands and the game feed."""

import asyncio
import os
import random
import re
import time
from collections import deque
from datetime import datetime, timezone
from functools import lru_cache
from io import BytesIO
from typing import Optional
from urllib.parse import urlparse

import aiohttp
import discord
from PIL import Image, ImageChops, ImageDraw, ImageFilter

import claims

Image.MAX_IMAGE_PIXELS = 40_000_000  # refuse decompression bombs (a small file that unpacks to a huge picture)

# ------------------------------------------------------------------ config

PLACE_RE = re.compile(r"roblox\.com/(?:[a-z]{2}(?:-[a-z]{2,4})?/)?games/(\d{1,20})", re.I)
# discord.gg/abc, discord.com/invite/abc, discordapp.com/invite/abc (with or without https://)
DISCORD_RE = re.compile(
    r"(?:https?://)?(?:www\.)?(?:discord\.gg|discord(?:app)?\.com/invite)/([A-Za-z0-9-]{2,32})",
    re.I,
)
IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp")

MAX_LOG_IMAGES = 20
THUMBNAILS = 4  # game screenshots shown on /stats and in the feed (0 = none)
GALLERY_LIMIT = 10  # Discord allows max 10 items per media gallery
MAX_FILES_PER_MESSAGE = 10  # Discord allows max 10 attachments per message
MAX_DISCORD_BUTTONS = 5  # Discord allows max 5 buttons per row
SEPARATOR_WIDTH = 120  # width of the neon divider between joined images

REQUEST_TIMEOUT = 15  # seconds per Roblox request
GAME_TTL = 60  # repeated lookups of the same game reuse the result for this long
DAY = 24 * 3600  # group info, social links and owner bios are cached for a day

# Custom emojis used on the link buttons: key -> (emoji name, fallback if not found).
# They are looked up by name (case-insensitive) in every server the bot is in AND in the bot's
# own application emojis (Developer Portal > your app > Emojis).
EMOJI_SPEC = {
    "discord": ("DISCORD", "💬"),
    "roblox": ("ROBLOX", "🎮"),
}
_EMOJIS = {}


class GameStatsError(Exception):
    pass


class RateLimited(GameStatsError):
    pass


def safe_ext(filename: str, default: str = ".png") -> str:
    """The file extension of an upload, but only if it is a known image type (it ends up in attachment:// URLs)."""
    ext = os.path.splitext(filename or "")[1].lower()
    return ext if ext in IMAGE_EXTS else default


def is_image(att) -> bool:
    return (att.content_type or "").startswith("image/") or att.filename.lower().endswith(IMAGE_EXTS)


# ----------------------------------------------------------------- caching


class TTLCache:
    """A dict whose entries expire, with a size cap. get() returns None on a miss."""

    def __init__(self, ttl: float, max_size: int):
        self.ttl = ttl
        self.max_size = max_size
        self._data = {}

    def get(self, key):
        hit = self._data.get(key)
        if hit and time.monotonic() - hit[0] < self.ttl:
            return hit[1]
        return None

    def put(self, key, value):
        if len(self._data) >= self.max_size:
            now = time.monotonic()
            self._data = {k: v for k, v in self._data.items() if now - v[0] < self.ttl}
            if len(self._data) >= self.max_size:
                self._data.clear()
        self._data[key] = (time.monotonic(), value)


_GAME_CACHE = TTLCache(GAME_TTL, 200)
_SOCIAL_CACHE = TTLCache(DAY, 5000)  # ("game" | "group", id) -> social link entries
_GROUP_CACHE = TTLCache(DAY, 5000)  # group id -> group info
_BIO_CACHE = TTLCache(DAY, 5000)  # user id -> profile bio
_warned_no_cookie = False

LAST_WARNINGS = deque(maxlen=50)  # recent problems from optional lookups, shown by /feedscan


def warn(msg: str):
    print(msg)
    LAST_WARNINGS.append(msg)


# ------------------------------------------------------------ http + pacing

LAST_429 = 0.0  # monotonic time of the last "too many requests" answer from Roblox
RATE_LIMIT_COUNT = 0  # how many 429s so far (lets callers tell if THEIR requests got limited)


def recently_rate_limited(seconds: float = 20) -> bool:
    return time.monotonic() - LAST_429 < seconds


class _Gate:
    """Adaptive pacing for one Roblox API (requests per second, spaced evenly, never in bursts).

    * Speeds up gently while requests succeed (fast up to the last known safe speed, careful above it).
    * On a 429 it halves its speed, remembers 70% of the old speed as the new "safe" speed, and PAUSES
      EVERY request to that API until Retry-After has passed (including ones already waiting).
    So it settles just under whatever limit Roblox currently applies to this IP."""

    def __init__(self, start: float, floor: float, ceiling: float):
        self.rate = start
        self.floor = floor
        self.ceiling = ceiling
        self.safe = ceiling
        self._next = 0.0
        self._blocked_until = 0.0
        self._streak = 0
        self._last_cut = 0.0

    @property
    def interval(self) -> float:
        return 1 / self.rate

    def penalty(self) -> float:
        """Seconds this API is still paused for."""
        return max(0.0, self._blocked_until - time.monotonic())

    async def wait(self):
        while True:
            now = time.monotonic()
            if now < self._blocked_until:  # paused after a 429: everybody waits, nobody sneaks through
                await asyncio.sleep(self._blocked_until - now)
                continue
            start = max(now, self._next)  # reserve a slot (no await between read and write, so no race)
            self._next = start + 1 / self.rate
            if start > now:
                await asyncio.sleep(start - now)
            if time.monotonic() >= self._blocked_until:  # a 429 may have landed while we slept
                return

    def ok(self):
        self._streak += 1
        if self._streak >= 20:
            self._streak = 0
            if self.rate < self.safe:
                self.rate = min(self.ceiling, self.rate * 1.25)
            else:
                self.rate = min(self.ceiling, self.rate * 1.03)  # above the old limit: creep

    def limited(self, wait: float):
        now = time.monotonic()
        self._streak = 0
        if now - self._last_cut > 2:  # parallel requests share one 429; cut once, not N times
            self.safe = max(self.floor, self.rate * 0.7)
            self.rate = max(self.floor, self.rate * 0.5)
            self._last_cut = now
        self._blocked_until = max(self._blocked_until, now + wait)


# name -> (start, slowest, fastest) in requests per second
_GATES = {
    "explore": _Gate(1.0, 0.15, 4),
    "search": _Gate(1.0, 0.15, 3),
    "games": _Gate(4.0, 0.5, 12),
    "thumbs": _Gate(3.0, 0.5, 8),
    "groups": _Gate(3.0, 0.3, 8),
    "users": _Gate(3.0, 0.3, 8),
    "other": _Gate(3.0, 0.3, 8),
}
_GATE_HOSTS = (
    ("explore-api", "explore"),
    ("search-api", "search"),
    ("//games.roblox.com", "games"),
    ("//thumbnails.roblox.com", "thumbs"),
    ("//groups.roblox.com", "groups"),
    ("//users.roblox.com", "users"),
)


def _gate_for(url: str) -> _Gate:
    for needle, name in _GATE_HOSTS:
        if needle in url:
            return _GATES[name]
    return _GATES["other"]


def gate_penalty(name: str) -> float:
    return _GATES[name].penalty()


def gate_report() -> str:
    """Current pacing per API, shown by /feedscan."""
    return ", ".join(f"{k} {g.rate:.1f}/s" for k, g in _GATES.items() if k != "other")


_session = None


def get_session() -> aiohttp.ClientSession:
    """One shared session, so connections to Roblox are reused instead of reopened per request.
    The dummy cookie jar keeps cookies Roblox sets from leaking into later requests."""
    global _session
    if _session is None or _session.closed:
        _session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT),
            connector=aiohttp.TCPConnector(limit=40, ttl_dns_cache=300),
            cookie_jar=aiohttp.DummyCookieJar(),
        )
    return _session


async def close_session():
    if _session is not None and not _session.closed:
        await _session.close()


def _retry_after(resp) -> float:
    try:
        wait = max(1.0, float(resp.headers.get("Retry-After", 4)))
    except (TypeError, ValueError):
        wait = 4.0
    return wait + random.uniform(0, 1)  # jitter, so waiting requests don't all wake in the same instant


async def request_json(url: str, headers: dict = None, retries: int = 2):
    """GET json, paced per API by an adaptive gate. On HTTP 429 the whole API pauses for Retry-After
    (up to 15s) and the request is retried up to `retries` times."""
    global LAST_429, RATE_LIMIT_COUNT
    gate = _gate_for(url)
    session = get_session()
    for attempt in range(retries + 1):
        await gate.wait()
        # a request carrying the Roblox cookie never follows redirects (the cookie must not travel elsewhere)
        async with session.get(url, headers=headers, allow_redirects=not headers) as r:
            if r.status == 429:
                LAST_429 = time.monotonic()
                RATE_LIMIT_COUNT += 1
                wait = _retry_after(r)
                gate.limited(wait)
                if attempt < retries and wait <= 15:
                    continue
                raise RateLimited(f"Roblox is rate limiting me, try again in about {int(wait)}s.")
            r.raise_for_status()
            gate.ok()
            return await r.json(content_type=None)


async def safe_json(url: str, label: str, headers: dict = None, retries: int = 2):
    """Optional lookups must never break a command.
    Returns the data, {} when Roblox says there is nothing there (400/403/404), or None when the
    lookup failed for a temporary reason (rate limit, 5xx, timeout, bad cookie): None must never be
    treated as "no Discord", only as "try again later"."""
    try:
        return await request_json(url, headers, retries)
    except RateLimited as e:
        warn(f"[{label}] {e}")
    except aiohttp.ClientResponseError as e:
        if e.status in (400, 403, 404):
            return {}
        warn(f"[{label}] HTTP {e.status}")
    except asyncio.TimeoutError:
        warn(f"[{label}] timed out")
    except Exception as e:
        warn(f"[{label}] failed: {e!r}")
    return None


# ------------------------------------------------------------ roblox cookie

ROBLOX_WARNING_PREFIX = (
    "_|WARNING:-DO-NOT-SHARE-THIS.--Sharing-this-will-allow-someone-to-log-in-as-you-"
    "and-to-steal-your-ROBUX-and-items.|_"
)


@lru_cache(maxsize=1)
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


def _cookie_headers():
    cookie = _roblox_cookie()
    return {"Cookie": f".ROBLOSECURITY={cookie}"} if cookie else None


async def check_cookie():
    """Startup self-test: prints whether the Roblox cookie is loaded and accepted."""
    headers = _cookie_headers()
    if not headers:
        print("[cookie] NOT FOUND. Set ROBLOX_COOKIE or create roblox_cookie.txt next to main.py")
        return
    print(f"[cookie] loaded ({len(_roblox_cookie())} characters; a full cookie is roughly 750+)")
    try:
        async with get_session().get(
            "https://users.roblox.com/v1/users/authenticated", headers=headers, allow_redirects=False
        ) as r:
            if r.status == 200:
                print(f"[cookie] OK, logged in as {(await r.json()).get('name')}")
            else:
                print(f"[cookie] REJECTED by Roblox (HTTP {r.status}). Get a fresh cookie, and don't log out of that account.")
    except Exception as e:
        print(f"[cookie] couldn't test it: {e}")


# ----------------------------------------------------------------- helpers


def parse_iso(iso: str) -> datetime:
    """Roblox timestamps ('2024-01-02T03:04:05.1234567Z') -> aware UTC datetime."""
    return datetime.fromisoformat(re.sub(r"\.\d+", "", iso).replace("Z", "+00:00")).astimezone(timezone.utc)


def _ts(iso) -> str:
    try:
        return f"<t:{int(parse_iso(iso).timestamp())}:D>"
    except (TypeError, ValueError):
        return "N/A"


def _genre_text(game: dict) -> str:
    genre = game.get("genre_l1") or game.get("genre") or "N/A"
    subgenre = game.get("genre_l2")
    return f"{genre} / {subgenre}" if subgenre else genre


def _game_url(game: dict) -> str:
    return f"https://www.roblox.com/games/{game['rootPlaceId']}"


# ------------------------------------------------------------------ emojis


async def load_emojis(bot):
    """Finds the DISCORD / ROBLOX emojis by name. Safe to call many times."""
    pool = list(bot.emojis)  # emojis from the servers the bot is in
    try:
        pool += await bot.fetch_application_emojis()  # emojis uploaded to the bot itself
    except Exception as e:
        print(f"[emoji] couldn't read application emojis: {e}")
    by_name = {}
    for e in pool:
        by_name.setdefault(e.name.lower(), e)
    for key, (name, _fallback) in EMOJI_SPEC.items():
        e = by_name.get(name.lower())
        if e:
            _EMOJIS[key] = discord.PartialEmoji(name=e.name, id=e.id, animated=getattr(e, "animated", False))
    missing = [name for key, (name, _) in EMOJI_SPEC.items() if key not in _EMOJIS]
    if missing:
        print(f"[emoji] not found: {', '.join(missing)} (using plain emojis instead)")


def get_emoji(key: str):
    """The custom emoji if the bot can see it, otherwise a normal unicode emoji."""
    return _EMOJIS.get(key) or EMOJI_SPEC[key][1]


# --------------------------------------------------------- discord links
# A "link set" is {"group": {...} | None, "owner": {...} | None, "discord": [(url, tag), ...]}
# where tag says where the invite was found: Game / Group / Owner.


def _ensure_scheme(url: str) -> str:
    url = (url or "").strip()
    return url if url.lower().startswith(("http://", "https://")) else f"https://{url}"


def _text_pairs(text: str, tag: str) -> list:
    """Discord invites mentioned in free text."""
    return [(f"https://discord.gg/{m.group(1)}", tag) for m in DISCORD_RE.finditer(text or "")]


def _social_pairs(entries: list, tag: str) -> list:
    """Discord links among Roblox social-link entries ({'type', 'url', 'title'})."""
    pairs = []
    for link in entries or []:
        raw = (link.get("url") or "").strip()
        if not raw:
            continue
        invite = DISCORD_RE.search(raw)
        if invite:
            pairs.append((f"https://discord.gg/{invite.group(1)}", tag))
        elif (link.get("type") or "").lower() == "discord":
            url = _ensure_scheme(raw)
            host = (urlparse(url).hostname or "").lower()
            if len(url) <= 512 and (host == "discord.gg" or host.endswith((".discord.com", ".discordapp.com")) or host in ("discord.com", "discordapp.com")):
                pairs.append((url, tag))  # anything else could break the link button and the whole post
    return pairs


def _dedupe(pairs: list) -> list:
    """First source wins when the same link shows up more than once."""
    seen, out = set(), []
    for url, tag in pairs:
        if url and url.lower() not in seen:
            seen.add(url.lower())
            out.append((url, tag))
    return out


async def _social_entries(kind: str, ident):
    """Social links of a game or a group (needs a logged-in cookie). Cached for a day.
    Returns a list, or None if the lookup failed temporarily (so callers don't treat it as 'none')."""
    key = (kind, ident)
    cached = _SOCIAL_CACHE.get(key)
    if cached is not None:
        return cached
    headers = _cookie_headers()
    if not headers:  # Roblox answers 401 to anonymous requests, so don't even try
        global _warned_no_cookie
        if not _warned_no_cookie:
            _warned_no_cookie = True
            warn("[socials] skipped: set ROBLOX_COOKIE to read game/group social links")
        return []
    if kind == "game":
        url = f"https://games.roblox.com/v1/games/{ident}/social-links/list"
    else:
        url = f"https://groups.roblox.com/v1/groups/{ident}/social-links"
    data = await safe_json(url, f"{kind}-socials (401 = bad/expired ROBLOX_COOKIE)", headers)
    if data is None:  # temporary failure: don't cache, try again next time
        return None
    entries = data.get("data") or []
    _SOCIAL_CACHE.put(key, entries)
    return entries


async def _group_info(group_id):
    """Group info dict, {} if it doesn't exist, None on a temporary failure."""
    cached = _GROUP_CACHE.get(group_id)
    if cached is not None:
        return cached
    info = await safe_json(f"https://groups.roblox.com/v1/groups/{group_id}", "group")
    if info is not None:
        _GROUP_CACHE.put(group_id, info)
    return info


async def _user_bio(user_id):
    cached = _BIO_CACHE.get(user_id)
    if cached is not None:
        return cached
    info = await safe_json(f"https://users.roblox.com/v1/users/{user_id}", "user-bio")
    if info is None:
        return None
    bio = info.get("description") or ""
    _BIO_CACHE.put(user_id, bio)
    return bio


def _owner(user_id, name) -> dict:
    return {"name": name or "Owner", "url": f"https://www.roblox.com/users/{user_id}/profile"}


async def collect_links(game: dict, quick: bool = False, owner_links: bool = True) -> dict:
    """Finds the Roblox group, the owner and every Discord link of a game.

    Sources, cheapest first: game description (free) -> game social links -> group social links
    -> group page (its description) -> owner's profile bio (only if owner_links).
    quick=True checks them one by one and stops at the first Discord found (used to decide if a
    game is worth posting); quick=False reads them in parallel and collects them all.
    owner_links=False ignores the owner's profile: only the GAME and its GROUP count (the feed).

    The result has "complete": False when some lookup failed temporarily and no Discord was found,
    so the caller knows "no Discord" isn't certain and must not cache it.
    """
    creator = game.get("creator") or {}
    creator_id = creator.get("id")
    is_group = bool(creator_id) and creator.get("type") == "Group"
    group = owner = owner_id = None
    failed = False

    if is_group:
        group = {
            "name": creator.get("name") or "Group",
            "url": f"https://www.roblox.com/communities/{creator_id}",
        }
    elif creator_id:  # a user made the game, so they are the owner
        owner_id = creator_id
        owner = _owner(creator_id, creator.get("name"))

    async def game_socials():
        nonlocal failed
        if not game.get("id"):
            return []
        entries = await _social_entries("game", game["id"])
        failed |= entries is None
        return _social_pairs(entries, "Game")

    async def group_socials():
        nonlocal failed
        if not is_group:
            return []
        entries = await _social_entries("group", creator_id)
        failed |= entries is None
        return _social_pairs(entries, "Group")

    async def group_page():
        nonlocal owner, owner_id, failed
        if not is_group:
            return []
        info = await _group_info(creator_id)
        if info is None:
            failed = True
            return []
        group["name"] = info.get("name") or group["name"]
        owner_info = info.get("owner") or {}
        if owner_info.get("userId"):
            owner_id = owner_info["userId"]
            owner = _owner(owner_id, owner_info.get("username") or owner_info.get("displayName"))
        return _text_pairs(info.get("description"), "Group")

    async def owner_bio():
        nonlocal failed
        if not (owner_links and owner_id):
            return []
        bio = await _user_bio(owner_id)
        failed |= bio is None
        return _text_pairs(bio, "Owner")

    pairs = _text_pairs(game.get("description"), "Game")
    if quick:
        for source in (game_socials, group_socials, group_page, owner_bio):
            if pairs:
                break
            pairs += await source()
    else:
        parallel = [game_socials(), group_socials(), group_page()]
        if not is_group:  # the owner is already known, so their bio can load alongside the rest
            parallel.append(owner_bio())
        for part in await asyncio.gather(*parallel):
            pairs += part
        if is_group:  # the owner is only known once the group page is read
            pairs += await owner_bio()

    found = _dedupe(pairs)
    return {"group": group, "owner": owner, "discord": found, "complete": bool(found) or not failed}


# ------------------------------------------------------- shared fetching

_VOTES_URL = "https://games.roblox.com/v1/games/votes?universeIds={ids}"
_ICONS_URL = "https://thumbnails.roblox.com/v1/games/icons?universeIds={ids}&size=512x512&format=Png"
_THUMBS_URL = (
    "https://thumbnails.roblox.com/v1/games/multiget/thumbnails"
    "?universeIds={ids}&countPerUniverse={count}&defaults=true&size=768x432&format=Png&isCircular=false"
)


async def _nothing() -> dict:
    return {}


async def _fetch_extras(ids: str, thumbs: int):
    """Votes, icons and screenshots for one or many universes (comma-separated ids), all at once.
    Returns three dicts keyed by universe id. These are optional: a failure just leaves gaps."""
    votes, icons, shots = await asyncio.gather(
        safe_json(_VOTES_URL.format(ids=ids), "votes"),
        safe_json(_ICONS_URL.format(ids=ids), "icons"),
        safe_json(_THUMBS_URL.format(ids=ids, count=thumbs), "thumbnails") if thumbs else _nothing(),
    )
    votes, icons, shots = votes or {}, icons or {}, shots or {}
    vote_map = {v["id"]: v for v in votes.get("data", []) if "id" in v}
    icon_map = {i["targetId"]: i["imageUrl"] for i in icons.get("data", []) if i.get("imageUrl") and "targetId" in i}
    thumb_map = {
        entry.get("universeId"): [
            t["imageUrl"]
            for t in entry.get("thumbnails", [])
            if t.get("imageUrl") and t.get("state", "Completed") == "Completed"
        ][:thumbs]
        for entry in shots.get("data", [])
    }
    return vote_map, icon_map, thumb_map


def _game_data(game: dict, vote_map: dict, icon_map: dict, thumb_map: dict, links: dict) -> dict:
    uid = game["id"]
    up = vote_map.get(uid, {}).get("upVotes", 0)
    down = vote_map.get(uid, {}).get("downVotes", 0)
    total = up + down
    return {
        "universe_id": uid,
        "game": game,
        "up": up,
        "down": down,
        "ratio": f"{up / total * 100:.1f}%" if total else "N/A",
        "icon": icon_map.get(uid),
        "thumbs": thumb_map.get(uid, []),
        "links": links,
    }


async def fetch_game_data(link: str, with_links: bool = False, thumbs: int = 0) -> dict:
    """Everything the game card needs for one Roblox game link."""
    match = PLACE_RE.search(link)
    if not match:
        raise GameStatsError("That doesn't look like a valid Roblox game link.")
    place_id = match.group(1)
    cache_key = (place_id, with_links, thumbs)
    cached = _GAME_CACHE.get(cache_key)
    if cached is not None:
        return cached

    extras = None
    try:
        universe = await request_json(f"https://apis.roblox.com/universes/v1/places/{place_id}/universe")
        universe_id = universe.get("universeId")
        if not universe_id:
            raise GameStatsError("I couldn't find that game.")

        # votes, icon and screenshots only need the universe id, so they load while the details do
        extras = asyncio.create_task(_fetch_extras(str(universe_id), thumbs))
        details = await request_json(f"https://games.roblox.com/v1/games?universeIds={universe_id}")
        if not details.get("data"):
            raise GameStatsError("I couldn't find that game.")
        game = details["data"][0]
        links = await collect_links(game) if with_links else {}
        vote_map, icon_map, thumb_map = await extras
    except aiohttp.ClientResponseError as e:
        if e.status in (400, 404):
            raise GameStatsError("I couldn't find that game.") from e
        raise GameStatsError("Couldn't reach Roblox right now, try again later.") from e
    except (aiohttp.ClientError, asyncio.TimeoutError) as e:
        raise GameStatsError("Couldn't reach Roblox right now, try again later.") from e
    finally:
        if extras is not None and not extras.done():
            extras.cancel()

    result = _game_data(game, vote_map, icon_map, thumb_map, links)
    _GAME_CACHE.put(cache_key, result)
    return result


EXTRAS_CHUNK = 50  # ids per votes / icons / screenshots request (the endpoints cap the list)


async def build_game_data_batch(games: list, owner_links: bool = False) -> dict:
    """universe id -> game data (same shape as fetch_game_data) for many games at once.
    Votes, icons and screenshots are fetched in chunks of EXTRAS_CHUNK ids, all chunks side by side."""
    if not games:
        return {}
    chunks = [games[i : i + EXTRAS_CHUNK] for i in range(0, len(games), EXTRAS_CHUNK)]
    extras, all_links = await asyncio.gather(
        asyncio.gather(*(_fetch_extras(",".join(str(g["id"]) for g in c), THUMBNAILS) for c in chunks)),
        asyncio.gather(*(collect_links(g, owner_links=owner_links) for g in games)),  # mostly cached
    )
    vote_map, icon_map, thumb_map = {}, {}, {}
    for v, i, t in extras:
        vote_map.update(v)
        icon_map.update(i)
        thumb_map.update(t)
    return {g["id"]: _game_data(g, vote_map, icon_map, thumb_map, links) for g, links in zip(games, all_links)}


# ---------------------------------------------------------- game card


class GameView(discord.ui.LayoutView):
    """The game card used by /stats, /log and the feed (Components V2): info, stats, images, links.

    image_names are attachments sent with the message; the game's screenshots, if any, follow them.
    detailed=True adds creator, price and max players (used by /stats).
    claimed=None looks the game up in the claim system to decide if its Messaged button is disabled;
    True / False forces it.
    """

    def __init__(
        self,
        data: dict,
        image_names: list = (),
        detailed: bool = False,
        claimed: Optional[bool] = None,
        prompt: str = "",
    ):
        super().__init__()
        game = data["game"]
        links = data.get("links") or {}

        # Container 1: name, universe id, genre (+ icon on the right)
        header_lines = [
            f"**{discord.utils.escape_markdown(str(game.get('name') or 'Unknown'))}**",
            f"**Universe ID**: `{data['universe_id']}`",
            f"**Genre**: {_genre_text(game)}",
        ]
        if detailed:
            creator = game.get("creator") or {}
            header_lines.append(
                f"**Creator**: {discord.utils.escape_markdown(str(creator.get('name', 'N/A')))} ({creator.get('type', 'N/A')})"
            )
        header = discord.ui.TextDisplay("\n".join(header_lines))
        if data["icon"]:
            self.add_item(discord.ui.Container(discord.ui.Section(header, accessory=discord.ui.Thumbnail(data["icon"]))))
        else:
            self.add_item(discord.ui.Container(header))

        # Container 2: stats
        stat_lines = [
            f"**Active Players:** {game.get('playing', 0):,}",
            f"**Total Visits:** {game.get('visits', 0):,}",
            f"**Favourites:** {game.get('favoritedCount', 0):,}",
            f"**Likes:** {data['up']:,} • **Dislikes:** {data['down']:,}",
            f"**Like Ratio:** {data['ratio']}",
        ]
        if detailed:
            price = game.get("price")
            stat_lines.append(f"**Max Players:** {game.get('maxPlayers', 'N/A')}")
            stat_lines.append(f"**Price:** {f'{price:,} Robux' if price else 'Free'}")
        stat_lines.append(f"**Created on:** {_ts(game.get('created'))}")
        stat_lines.append(f"**Updated on:** {_ts(game.get('updated'))}")
        self.add_item(discord.ui.Container(discord.ui.TextDisplay("\n".join(stat_lines))))

        # Container 3: images
        media = [f"attachment://{n}" for n in image_names] + list(data.get("thumbs") or [])
        if media:
            images = discord.ui.Container()
            for i in range(0, len(media), GALLERY_LIMIT):
                images.add_item(
                    discord.ui.MediaGallery(*[discord.MediaGalleryItem(m) for m in media[i : i + GALLERY_LIMIT]])
                )
            self.add_item(images)

        # Container 4: ROBLOX [Game] | ROBLOX [Group] | Messaged and, if found, DISCORD [Game/Group/Owner]
        def button(label, url, emoji_key):
            return discord.ui.Button(style=discord.ButtonStyle.link, label=label, url=url, emoji=get_emoji(emoji_key))

        roblox_row = [button("ROBLOX [Game]", _game_url(game), "roblox")]
        if links.get("group"):
            roblox_row.append(button("ROBLOX [Group]", links["group"]["url"], "roblox"))
        if claims.enabled():  # greyed out while the game is claimed (messaged / has an open ticket)
            uid = str(data["universe_id"])
            roblox_row.append(claims.MessagedButton(uid, disabled=claims.is_claimed(uid) if claimed is None else claimed))
        rows = [discord.ui.ActionRow(*roblox_row)]
        discord_row = [button(f"DISCORD [{tag}]", url, "discord") for url, tag in (links.get("discord") or [])[:MAX_DISCORD_BUTTONS]]
        if discord_row:
            rows.append(discord.ui.ActionRow(*discord_row))
        self.add_item(discord.ui.Container(*rows))

        # Container 5 (optional): the feed's custom prompt, with <game_name> / <game_link> filled in
        text = fill_prompt(prompt, game)
        if text:
            self.add_item(discord.ui.Container(discord.ui.TextDisplay(text)))


def fill_prompt(prompt: str, game: dict) -> str:
    """Replaces <game_name> and <game_link> in a prompt. A blank prompt gives "" (= no extra container)."""
    prompt = (prompt or "").strip()
    if not prompt:
        return ""
    values = {"<game_name>": str(game.get("name") or ""), "<game_link>": _game_url(game)}
    # one pass, so a game NAME containing "<game_link>" can't be rewritten by the second replacement
    text = re.sub(r"<game_name>|<game_link>", lambda m: values[m.group(0)], prompt)
    return text[:4000]  # Discord's limit for one text display


# ------------------------------------------------------------------ /stats


async def get_game_stats(link: str) -> GameView:
    data = await fetch_game_data(link, with_links=True, thumbs=THUMBNAILS)
    return GameView(data, detailed=True)


# -------------------------------------------------------------------- /log


def _separator(height: int) -> Image.Image:
    """Wide black band with glowing white neon edges, so joined images can't be mixed up."""
    w = SEPARATOR_WIDTH
    band = Image.new("RGB", (w, height), (0, 0, 0))
    draw = ImageDraw.Draw(band)
    for cx in (22, w - 23):
        draw.rectangle([cx - 7, 0, cx + 7, height], fill=(255, 255, 255))
    glow = band.filter(ImageFilter.GaussianBlur(12))
    return ImageChops.lighter(band, glow)  # crisp white lines plus a soft glow around them


def _merge_images(blobs: list) -> bytes:
    """Stitch images side by side with neon separators into one JPEG (runs in a thread)."""
    imgs = [Image.open(BytesIO(b)).convert("RGB") for b in blobs]
    height = min(im.height for im in imgs)
    resized = [
        im if im.height == height else im.resize((max(1, round(im.width * height / im.height)), height), Image.Resampling.LANCZOS)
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
        canvas = canvas.resize((4096, max(1, round(canvas.height * scale))), Image.Resampling.LANCZOS)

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

    async def single(i, att):
        return await att.to_file(filename=f"img{i}{safe_ext(att.filename)}")

    async def merged(i, pair):
        blobs = await asyncio.gather(*(a.read() for a in pair))
        jpeg = await asyncio.to_thread(_merge_images, list(blobs))
        return discord.File(BytesIO(jpeg), filename=f"img{i}.jpg")

    files = await asyncio.gather(
        *(single(i, att) for i, att in enumerate(singles, 1)),
        *(merged(keep + p + 1, merge_src[j : j + 2]) for p, j in enumerate(range(0, len(merge_src), 2))),
    )
    return GameView(data, [f.filename for f in files]), list(files)
