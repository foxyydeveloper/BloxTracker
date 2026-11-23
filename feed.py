"""Auto game feed: every few seconds the bot looks for Roblox games that match a channel's
CCU / visits / age ranges and posts them (same card as /log, with the game's screenshots)."""

import asyncio
import itertools
import json
import math
import os
import random
import time
import traceback
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import quote

import aiohttp
from discord.ext import tasks

import utils
from utils import GameView, RateLimited, build_game_data_batch, collect_links, parse_iso, request_json, safe_json, warn

# ------------------------------------------------------------------ config
# Every feed needs a "channel_id" and AT LEAST ONE filter below; a game must pass all the filters
# a feed has. Leave a filter out to ignore it.
#   "ccu":      (min, max)  players right now, inclusive
#   "visits":   (min, max)  total visits, inclusive
#   "days_old": (min, max)  game age in days, inclusive
#   "keywords": ["a", "b"]  the game name contains ANY of these (not case sensitive, "+1" works too)
FEEDS = [
    {"channel_id": 1573326648265150634, "ccu": (20, 100), "visits": (0, 100_000), "days_old": (0, 30)},
    {"channel_id": 1573326685388939274, "ccu": (100, 500), "visits": (0, 500_000), "days_old": (0, 60)},
    {"channel_id": 1573326748303499294, "ccu": (500, 10000), "visits": (0, 2_500_000), "days_old": (0, 60)},
    # Example: a keyword feed, optionally narrowed down by any other filter
    # {"channel_id": 123456789012345678, "keywords": ["ragdoll", "+1", "egg", "build"], "days_old": (0, 30)},
]
FILTERS = ("ccu", "visits", "days_old", "keywords")


def _validate_feeds():
    for feed in FEEDS:
        if "channel_id" not in feed:
            raise ValueError(f"FEEDS entry without a channel_id: {feed}")
        unknown = set(feed) - {"channel_id", *FILTERS}
        if unknown:
            raise ValueError(f"FEEDS {feed['channel_id']}: unknown setting(s) {sorted(unknown)}")
        if not any(feed.get(f) for f in FILTERS):
            raise ValueError(f"FEEDS {feed['channel_id']}: add at least one of {', '.join(FILTERS)}")
        if "keywords" in feed:
            feed["keywords"] = tuple(k.strip().lower() for k in feed["keywords"] if k.strip())


_validate_feeds()
FEED_KEYWORDS = [k for feed in FEEDS for k in feed.get("keywords", ())]

SCAN_GAP_SECONDS = 5  # pause between scans (the next scan starts this long after the last one ENDS)
POSTS_PER_CYCLE = 25  # max new games posted per channel per scan
MIN_POSTS_PER_SCAN = 3  # aim for at least this many posts per scan (see REQUIRE_DISCORD)
REQUIRE_DISCORD = True  # True = ONLY post games that have a Discord link
POST_DELAY = 0.2  # seconds between Discord posts to the same channel
MAX_REMEMBERED = 5000  # posted games remembered per channel

MAX_SORTS = 60  # chart sorts read per variant (Roblox caps each sort at ~100 games)
VARIANTS_PER_SCAN = 6  # chart variants (device/country) read in parallel each scan
SORT_CONCURRENCY = 10  # chart sorts read at the same time (utils.py paces each API on its own)
KEYWORDS_PER_CYCLE = 30  # general keyword searches per scan (rotates through SEARCH_KEYWORDS)
PRIORITY_PER_CYCLE = 8  # "new game" searches per scan (rotates through PRIORITY_KEYWORDS)
SEARCH_CONCURRENCY = 5  # keyword searches running at the same time
RATE_LIMIT_COOLDOWN = 30  # after search gets a 429, skip searches this long; doubles on each repeat
MAX_COOLDOWN = 120  # ...but never longer than 5 minutes

DETAILS_CHUNK = 50  # Roblox rejects more than 50 universe IDs per request
DETAILS_REQUEST_BUDGET = 200  # max details requests per scan
DETAILS_CONCURRENCY = 8  # details requests at the same time
MAX_DISCORD_CHECKS = 500  # games checked for a Discord link per scan
CHECK_WORKERS = 16  # Discord checks running at the same time
STRIKE_LIMIT = 25  # this many rate-limited checks in a row ends the scan's checking
NO_DISCORD_TTL = 6 * 3600  # a game found without a Discord link is not re-checked for this long
HAS_DISCORD_TTL = 24 * 3600  # a Discord link found for a game is reused for this long
PENDING_TTL = 30 * 60  # matches that couldn't be checked yet (rate limit / check budget) are retried this long
MAX_PENDING = 1000
NONMATCH_TTL_NEW = 60  # a game under 3 days old that matches no feed yet is looked at again after this long
NONMATCH_TTL = 300  # older games that match no feed yet: looked at again after this long

# Used even if Roblox's list of sorts can't be read
FALLBACK_SORTS = ["top-trending", "up-and-coming", "top-playing-now", "top-revisited", "fun-with-friends"]

# Charts differ per device and country, so every scan reads different variants and the bot
# sees many more games over time. A variant that returns nothing is skipped from then on.
CHART_VARIANTS = [
    ("computer", "all"), ("phone", "all"), ("console", "all"), ("tablet", "all"),
    ("computer", "us"), ("computer", "gb"), ("computer", "br"), ("computer", "de"),
    ("computer", "fr"), ("computer", "mx"), ("computer", "id"), ("computer", "ph"),
    ("computer", "tr"), ("computer", "ca"), ("computer", "au"),
    ("phone", "us"), ("phone", "gb"), ("phone", "br"), ("phone", "de"), ("phone", "id"), ("phone", "ph"),
    ("computer", "es"), ("computer", "it"), ("computer", "ru"), ("computer", "jp"), ("computer", "kr"),
    ("computer", "th"), ("computer", "vn"), ("computer", "pl"), ("computer", "nl"), ("computer", "in"),
    ("computer", "ar"), ("computer", "co"), ("computer", "cl"), ("computer", "sa"), ("computer", "za"),
]

# Words that often show up in the titles of brand-new games; a few are searched every scan
PRIORITY_KEYWORDS = [
    "new", "[new]", "update", "[update]", "beta", "alpha", "early access", "release",
    "just released", "new game", "2026", "codes", "free", "v1", "demo", "test", "playtest", "wip",
    "unreleased", "launch", "official", "grand opening", "day 1", "soon", "fresh",
    "discord", "join our discord", "community", "server", "group", "[free]", "[2026]", "reborn",
    "remake", "classic", "revamp", "v2", "chapter 1", "season 1", "event", "[event]",
]
PRIORITY_KEYWORDS = list(dict.fromkeys(FEED_KEYWORDS + PRIORITY_KEYWORDS))  # your feed keywords get searched too

SEARCH_KEYWORDS = [
    # Roblox staples
    "simulator", "tycoon", "obby", "tower defense", "rng", "idle", "clicker", "incremental",
    "merge", "anime", "brainrot", "grow", "steal", "pet", "egg hatch", "gacha", "lucky block",
    "luck", "spin", "trading", "collect", "upgrade", "rebirth",
    # Action / fighting
    "battlegrounds", "fighting", "sword", "swordfight", "boxing", "wrestling", "martial arts",
    "ninja", "samurai", "anime fighters", "brawl", "arena", "pvp", "duel", "assassin", "hunters",
    "raid", "boss", "dungeon", "gladiator", "superhero",
    # Shooter / military
    "shooter", "fps", "gun", "sniper", "war", "military", "army", "tank", "plane", "helicopter",
    "battle royale", "zombie", "apocalypse",
    # Adventure / RPG
    "rpg", "adventure", "quest", "fantasy", "medieval", "kingdom", "dragon", "magic", "wizard",
    "knight", "loot", "treasure", "legend", "heroes",
    # Open world / sandbox
    "open world", "sandbox", "building", "build", "craft", "mining", "survival", "island", "castle",
    "base",
    # Horror / mystery
    "horror", "scary", "backrooms", "haunted", "ghost", "creepy", "monster", "nightmare", "scp",
    "murder mystery", "escape", "mystery", "detective", "story",
    # Social / roleplay
    "roleplay", "hangout", "social", "avatar", "dress up", "fashion", "hair", "family", "school",
    "city", "town", "house", "cafe", "restaurant", "hotel", "camping", "vacation", "beach", "party",
    "dance", "music", "concert", "karaoke",
    # Casual / party
    "party games", "minigames", "obstacle", "parkour", "tag", "hide and seek", "prop hunt",
    "color block", "squid game", "floor is lava", "trivia", "quiz",
    # Sports
    "sports", "soccer", "football", "basketball", "baseball", "volleyball", "tennis", "golf",
    "hockey", "skate", "skateboard", "bmx", "bike", "rugby", "cricket", "fishing", "hunting",
    # Racing / vehicles
    "racing", "driving", "car", "drift", "truck", "bus", "train", "motorcycle", "boat", "naval",
    "pirate", "ship", "flying", "flight", "airport",
    # Jobs / sim life
    "farming", "farm", "garden", "cooking", "bakery", "pizza", "delivery", "shop", "store",
    "supermarket", "mall", "factory", "lumber", "bee", "lawn", "cleaning", "construction",
    "hospital", "police", "prison", "fire", "firefighter", "taxi",
    # Sci-fi
    "space", "alien", "robot", "mech", "cyberpunk", "futuristic", "galaxy", "planet", "laser",
    # Strategy / puzzle / learning
    "strategy", "puzzle", "maze", "logic", "escape room", "card", "board game", "chess", "math",
    "learn", "typing", "coding", "education", "drawing", "art",
    # Creatures / themes
    "dinosaur", "shark", "cat", "dog", "slime", "tamer", "creature", "wolf", "bear", "fox", "bunny",
    "fantasy pets",
    # Settings / seasons
    "western", "cowboy", "desert", "ocean", "jungle", "winter", "christmas", "halloween", "summer",
]

random.shuffle(SEARCH_KEYWORDS)  # different order after each restart, so every keyword gets its turn

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
POSTED_FILE = os.path.join(BASE_DIR, "posted_games.json")
DISCORD_CACHE_FILE = os.path.join(BASE_DIR, "discord_cache.json")
NEVER_FILE = os.path.join(BASE_DIR, "never_cache.json")

# A game older / more visited than EVERY feed allows can never match again. A feed without that
# filter has no limit, so then nothing is ever rejected on it (infinity).
MAX_AGE_DAYS = max(f["days_old"][1] if "days_old" in f else math.inf for f in FEEDS)
MAX_VISITS = max(f["visits"][1] if "visits" in f else math.inf for f in FEEDS)

# ------------------------------------------------------------------- state

_variant_cycle = itertools.cycle(CHART_VARIANTS)
_priority_cycle = itertools.cycle(PRIORITY_KEYWORDS)
_keyword_cycle = itertools.cycle(SEARCH_KEYWORDS)
_dead_variants = set()
_lock = None

_has_discord = {}  # universe id -> (epoch time, links)   games found WITH a Discord link
_no_discord = {}  # universe id -> epoch time             games found WITHOUT any Discord link
_pending = {}  # universe id -> epoch time first seen    matches not checked yet (rate limit / check budget)
_never = {}  # universe ids too old / too many visits for EVERY feed: they can never match again (ordered set)
_nonmatch = {}  # universe id -> epoch time to look again (matches no feed right now, but CCU moves)
_cache_dirty = False
_never_dirty = False


class _SearchCooldown:
    """Pauses keyword searches after a 429. The pause doubles on each repeat, up to MAX_COOLDOWN."""

    def __init__(self):
        self.until = 0.0
        self.length = 0.0

    def active(self) -> bool:
        return time.monotonic() < self.until

    def remaining(self) -> int:
        return max(0, int(self.until - time.monotonic()))

    def trip(self) -> float:
        self.length = min((self.length or RATE_LIMIT_COOLDOWN / 2) * 2, MAX_COOLDOWN)
        self.until = time.monotonic() + self.length
        return self.length

    def reset(self):
        self.length = 0.0


_search_cooldown = _SearchCooldown()


# ------------------------------------------------------------- persistence


def _read_json(path: str):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _write_json(path: str, data) -> bool:
    """Writes to a temp file first, so a crash can never leave a half-written cache behind."""
    tmp = f"{path}.tmp"
    try:
        with open(tmp, "w") as f:
            json.dump(data, f)
        os.replace(tmp, path)
        return True
    except OSError as e:
        print(f"[feed] couldn't save {path}: {e}")
        return False


def _load_never():
    """Only trusted if the feed limits are not wider than when it was saved (else old rejects could be wrong)."""
    data = _read_json(NEVER_FILE)
    try:
        if data and MAX_AGE_DAYS <= data["max_age"] and MAX_VISITS <= data["max_visits"]:
            _never.update(dict.fromkeys(int(x) for x in data["ids"]))
    except (KeyError, TypeError, ValueError):
        pass
    print(f"[feed] loaded {len(_never)} permanently rejected games (they are skipped, saving requests)")


def _save_never():
    global _never_dirty
    if _never_dirty:
        payload = {"max_age": MAX_AGE_DAYS, "max_visits": MAX_VISITS, "ids": list(_never)[-300_000:]}
        _never_dirty = not _write_json(NEVER_FILE, payload)


def _load_discord_cache():
    """Reads the Discord cache from disk so a restart doesn't throw it away."""
    data = _read_json(DISCORD_CACHE_FILE)
    if not isinstance(data, dict):
        return
    now = time.time()
    try:
        for k, v in (data.get("has") or {}).items():
            if now - v["t"] < HAS_DISCORD_TTL:
                _has_discord[int(k)] = (v["t"], v["links"])
        for k, t in (data.get("none") or {}).items():
            if now - t < NO_DISCORD_TTL:
                _no_discord[int(k)] = t
    except (KeyError, TypeError, ValueError):
        pass
    print(f"[feed] loaded Discord cache: {len(_has_discord)} with Discord, {len(_no_discord)} without")


def _save_discord_cache():
    global _cache_dirty
    if not _cache_dirty:
        return
    now = time.time()
    has = {u: e for u, e in _has_discord.items() if now - e[0] < HAS_DISCORD_TTL}
    none = {u: t for u, t in _no_discord.items() if now - t < NO_DISCORD_TTL}
    has = dict(sorted(has.items(), key=lambda kv: kv[1][0])[-3000:])  # keep the newest entries
    none = dict(sorted(none.items(), key=lambda kv: kv[1])[-10000:])
    _has_discord.clear()
    _has_discord.update(has)
    _no_discord.clear()
    _no_discord.update(none)
    payload = {
        "has": {str(u): {"t": t, "links": links} for u, (t, links) in has.items()},
        "none": {str(u): t for u, t in none.items()},
    }
    _cache_dirty = not _write_json(DISCORD_CACHE_FILE, payload)


def _load_posted() -> dict:
    data = _read_json(POSTED_FILE)
    return data if isinstance(data, dict) else {}


def _remember_discord(uid, links):
    global _cache_dirty
    _has_discord[uid] = (time.time(), links)
    _no_discord.pop(uid, None)
    _cache_dirty = True


def _remember_none(uid):
    global _cache_dirty
    _no_discord[uid] = time.time()
    _has_discord.pop(uid, None)
    _cache_dirty = True


_load_discord_cache()
_load_never()

# ------------------------------------------------------------ known rejects


def _age_days(created: str, now: datetime) -> float:
    return (now - parse_iso(created)).total_seconds() / 86400


def _in_range(value, rng) -> bool:
    return rng[0] <= value <= rng[1]


def _matches(g: dict, feed: dict, age: float) -> bool:
    if "ccu" in feed and not _in_range(g.get("playing", 0), feed["ccu"]):
        return False
    if "visits" in feed and not _in_range(g.get("visits", 0), feed["visits"]):
        return False
    if "days_old" in feed and not _in_range(age, feed["days_old"]):
        return False
    if feed.get("keywords"):
        name = (g.get("name") or "").lower()
        if not any(k in name for k in feed["keywords"]):
            return False
    return True


def _should_skip(uid, now: float) -> bool:
    """True for games that can't be new matches, so we don't waste a details request on them."""
    if uid in _never:
        return True
    until = _nonmatch.get(uid)
    return bool(until and now < until)


def _note_games(games: list, now_dt: datetime):
    """After a details lookup: remember which games are hopeless (permanent) or not matching yet (short)."""
    global _never_dirty
    t = time.time()
    for uid in [u for u, until in _nonmatch.items() if until < t]:
        del _nonmatch[uid]
    for g in games:
        uid = g.get("id")
        if uid is None:
            continue
        try:
            age = _age_days(g["created"], now_dt)
        except (KeyError, TypeError, ValueError):
            continue
        if age > MAX_AGE_DAYS or g.get("visits", 0) > MAX_VISITS:
            _never[uid] = None
            _nonmatch.pop(uid, None)
            _never_dirty = True
        elif not any(_matches(g, fd, age) for fd in FEEDS):
            _nonmatch[uid] = t + (NONMATCH_TTL_NEW if age < 3 else NONMATCH_TTL)


# --------------------------------------------------------------- discovery


def _walk(obj):
    """Yields every dict inside a JSON structure, outer ones first."""
    if isinstance(obj, dict):
        yield obj
        for v in obj.values():
            yield from _walk(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk(v)


def _universe_ids(obj) -> list:
    return [d["universeId"] for d in _walk(obj) if isinstance(d.get("universeId"), (int, str))]


def _game_sort_ids(obj) -> list:
    ids = [
        d["sortId"]
        for d in _walk(obj)
        if isinstance(d.get("sortId"), str) and str(d.get("contentType", "Games")).lower() == "games"
    ]
    return list(dict.fromkeys(ids))


def _next_variant():
    for _ in CHART_VARIANTS:
        variant = next(_variant_cycle)
        if variant not in _dead_variants:
            return variant
    return CHART_VARIANTS[0]


def _next_keywords() -> list:
    """A few "new game" words plus some general ones, rotating through both lists."""
    picks = [next(_priority_cycle) for _ in range(PRIORITY_PER_CYCLE)]
    picks += [next(_keyword_cycle) for _ in range(KEYWORDS_PER_CYCLE)]
    return list(dict.fromkeys(picks))


async def _read_variant(device: str, country: str, report: dict) -> list:
    """All game sorts of one chart variant, read in parallel (utils.py paces the requests)."""
    base = "https://apis.roblox.com/explore-api/v1"
    qs = f"sessionId={uuid.uuid4()}&device={device}&country={country}"
    sorts = await safe_json(f"{base}/get-sorts?{qs}", "explore-sorts")
    sort_ids = list(dict.fromkeys(_game_sort_ids(sorts) + FALLBACK_SORTS))[:MAX_SORTS]
    sem = asyncio.Semaphore(SORT_CONCURRENCY)

    async def read(sort_id):
        async with sem:
            content = await safe_json(f"{base}/get-sort-content?{qs}&sortId={quote(sort_id)}", f"sort:{sort_id}")
        return _universe_ids(content)

    results = await asyncio.gather(*(read(s) for s in sort_ids))
    found = [v for r in results for v in r]
    report["charts"].append((f"{device}/{country}", len(sort_ids), len(found)))
    if not found and (device, country) != CHART_VARIANTS[0] and not utils.recently_rate_limited(60):
        _dead_variants.add((device, country))  # this device/country gives nothing, stop asking
    return found


async def _run_searches(report: dict) -> list:
    """Keyword searches, a few at a time. A 429 pauses searching for a short, capped time."""
    if _search_cooldown.active():
        report["searches"].append(("(skipped)", f"cooling down {_search_cooldown.remaining()}s"))
        return []
    session_id = uuid.uuid4()
    sem = asyncio.Semaphore(SEARCH_CONCURRENCY)
    found = []

    async def one(kw):
        async with sem:
            if _search_cooldown.active():
                return
            url = f"https://apis.roblox.com/search-api/omni-search?searchQuery={quote(kw)}&sessionId={session_id}&pageType=all"
            try:
                result = await request_json(url)
            except RateLimited as e:
                warn(f"[search:{kw}] {e}")
                report["searches"].append((kw, "rate limited"))
                if not _search_cooldown.active():  # the first one to fail sets the pause
                    report["searches"].append(("(cooldown)", f"{int(_search_cooldown.trip())}s"))
                return
            except Exception as e:
                warn(f"[search:{kw}] failed: {e}")
                report["searches"].append((kw, "failed"))
                return
        _search_cooldown.reset()  # a search went through, so the next 429 starts from the base cooldown
        values = _universe_ids(result)
        report["searches"].append((kw, len(values)))
        found.extend(values)

    await asyncio.gather(*(one(kw) for kw in _next_keywords()))
    return found


async def discover_universe_ids(report: dict) -> list:
    """Universe IDs from several chart variants plus a batch of keyword searches, all at once."""
    variants = list(dict.fromkeys(_next_variant() for _ in range(VARIANTS_PER_SCAN)))
    report["variant"] = ", ".join(f"{d}/{c}" for d, c in variants)

    results = await asyncio.gather(
        *(_read_variant(d, c, report) for d, c in variants),
        _run_searches(report),
        return_exceptions=True,
    )
    ids = []
    for r in results:
        if isinstance(r, list):
            for v in r:
                try:
                    ids.append(int(v))
                except (TypeError, ValueError):
                    pass
    return list(dict.fromkeys(ids))


async def _details_batch(ids: list, budget: dict, depth: int = 0) -> list:
    """One details request. If Roblox answers 400, split the batch in two and retry
    (isolates a bad ID), within a small request budget."""
    if budget["left"] <= 0:
        return []
    budget["left"] -= 1
    url = f"https://games.roblox.com/v1/games?universeIds={','.join(str(x) for x in ids)}"
    try:
        return (await request_json(url)).get("data", [])
    except RateLimited as e:
        warn(f"[game-details] {e}")
        budget["left"] = 0
    except aiohttp.ClientResponseError as e:
        if e.status == 400 and len(ids) > 1 and depth < 3:
            mid = len(ids) // 2
            halves = await asyncio.gather(
                _details_batch(ids[:mid], budget, depth + 1), _details_batch(ids[mid:], budget, depth + 1)
            )
            return halves[0] + halves[1]
        if len(ids) > 1:
            warn(f"[game-details] HTTP {e.status}")
    except Exception as e:
        warn(f"[game-details] failed: {e}")
    return []


async def fetch_game_details(ids: list) -> list:
    """Live CCU / visits / created date for many games (50 per request, a few requests at once)."""
    budget = {"left": DETAILS_REQUEST_BUDGET}
    sem = asyncio.Semaphore(DETAILS_CONCURRENCY)

    async def one(chunk):
        async with sem:
            return await _details_batch(chunk, budget)

    parts = await asyncio.gather(*(one(ids[i : i + DETAILS_CHUNK]) for i in range(0, len(ids), DETAILS_CHUNK)))
    return [g for part in parts for g in part]


# --------------------------------------------------------------- filtering


def pick_games(games: list, feed: dict, seen: set, now: datetime) -> list:
    """Games matching a feed's ranges that weren't posted there yet, highest CCU first."""
    picks = []
    for g in games:
        uid = g.get("id")
        if uid is None or str(uid) in seen:
            continue
        try:
            age = _age_days(g["created"], now)
        except (KeyError, TypeError, ValueError):
            continue
        if _matches(g, feed, age):
            picks.append(g)
    picks.sort(key=lambda g: g.get("playing", 0), reverse=True)
    return picks


def _interleave(lists: list) -> list:
    """Round-robin over each channel's match list (already highest CCU first), so a busy
    high-CCU channel can't use up the whole check budget before the others get a turn."""
    seen, out = set(), []
    for i in range(max((len(lst) for lst in lists), default=0)):
        for lst in lists:
            if i < len(lst) and lst[i]["id"] not in seen:
                seen.add(lst[i]["id"])
                out.append(lst[i])
    return out


# ----------------------------------------------------------- discord checks


@dataclass
class _Budget:
    """What one scan's Discord checking has used so far."""

    checks: int = MAX_DISCORD_CHECKS
    found: int = 0
    limited: int = 0
    strikes: int = 0
    known_none: int = 0
    cached: int = 0
    unchecked: set = field(default_factory=set)


async def _check_game(g: dict, links_by_id: dict, budget: _Budget):
    """Quick Discord check of one game, cached for 24h. A 429 never counts as 'no Discord':
    the game goes on the retry list and is checked again next scan."""
    uid = g["id"]
    if uid in links_by_id:
        return
    now = time.time()
    hit = _has_discord.get(uid)
    if hit and now - hit[0] < HAS_DISCORD_TTL:
        links_by_id[uid] = hit[1]
        budget.cached += 1
        return
    t = _no_discord.get(uid)
    if t and now - t < NO_DISCORD_TTL:
        budget.known_none += 1
        return
    if budget.checks <= 0 or budget.strikes >= STRIKE_LIMIT:
        budget.unchecked.add(uid)
        return
    budget.checks -= 1
    before = utils.RATE_LIMIT_COUNT
    links = await collect_links(g, quick=True)
    limited = utils.RATE_LIMIT_COUNT != before
    if links.get("discord"):
        links_by_id[uid] = links
        _remember_discord(uid, links)
        budget.found += 1
        budget.strikes = 0
    elif limited:
        budget.limited += 1
        budget.strikes += 1
        budget.unchecked.add(uid)
        await asyncio.sleep(3)
    else:
        budget.strikes = 0
        _remember_none(uid)


async def _precheck(candidates: list, links_by_id: dict, budget: _Budget):
    """Checks many candidate games at once (CHECK_WORKERS at a time)."""
    sem = asyncio.Semaphore(CHECK_WORKERS)

    async def worker(g):
        async with sem:
            await _check_game(g, links_by_id, budget)

    await asyncio.gather(*(worker(g) for g in candidates), return_exceptions=True)


def _pending_ids(now: float) -> list:
    """Matches that couldn't be checked last scan; they are re-fetched together with the new games."""
    for uid in [u for u, first in _pending.items() if now - first > PENDING_TTL]:
        del _pending[uid]
    return list(_pending)


def _update_pending(candidates: list, unchecked: set):
    """Remembers candidates that weren't checked this scan; forgets the ones that were."""
    for g in candidates:
        uid = g["id"]
        if uid in unchecked:
            if uid in _pending or len(_pending) < MAX_PENDING:
                _pending.setdefault(uid, time.time())
        else:
            _pending.pop(uid, None)


def _pick_with_discord(matches: list, links_by_id: dict) -> list:
    """The first POSTS_PER_CYCLE matches that have a Discord link (game, group or owner)."""
    return [g for g in matches if g["id"] in links_by_id][:POSTS_PER_CYCLE]


def _top_up(selected: list, sources: list):
    """Fewer than MIN_POSTS_PER_SCAN games have a Discord: fill up with games that were
    confirmed to have none (never with games whose Discord status is still unknown)."""
    chosen = {(key, g["id"]) for _, key, g in selected}
    per_channel = defaultdict(int)
    for _, key, _g in selected:
        per_channel[key] += 1
    now = time.time()
    extra = []
    for entry, key, matches in sources:
        for g in matches:
            t = _no_discord.get(g["id"])
            if t and now - t < NO_DISCORD_TTL and (key, g["id"]) not in chosen:
                extra.append((entry, key, g))
    extra.sort(key=lambda x: x[2].get("playing", 0), reverse=True)
    for entry, key, g in extra:
        if len(selected) >= MIN_POSTS_PER_SCAN:
            break
        if per_channel[key] >= POSTS_PER_CYCLE:
            continue
        selected.append((entry, key, g))
        per_channel[key] += 1
        entry["topped_up"] = entry.get("topped_up", 0) + 1


# ----------------------------------------------------------------- posting


async def send_game(bot, channel_id: int, data: dict):
    channel = bot.get_channel(channel_id) or await bot.fetch_channel(channel_id)
    await channel.send(view=GameView(data))


async def _post_all(bot, selected: list, datas: dict, posted: dict):
    """Posts the selected games. Channels run side by side (each has its own Discord rate limit),
    games within one channel go out one after another."""
    by_channel = defaultdict(list)
    for entry, key, game in selected:
        by_channel[key].append((entry, game))

    async def post_channel(key, items):
        for entry, game in items:
            data = datas.get(game["id"])
            if not data:
                entry["errors"].append("missing data")
                continue
            if REQUIRE_DISCORD and not data["links"].get("discord"):
                continue  # the full lookup found no Discord after all: never post it
            try:
                await send_game(bot, entry["channel_id"], data)
            except Exception as e:
                print(f"[feed] failed to post {game.get('id')} to {key}: {e}")
                entry["errors"].append(str(e)[:80])
                continue
            entry["posted"].append(game.get("name", "?"))
            posted[key] = (list(posted.get(key, [])) + [game["id"]])[-MAX_REMEMBERED:]
            await asyncio.sleep(POST_DELAY)

    try:
        await asyncio.gather(*(post_channel(k, items) for k, items in by_channel.items()))
    finally:
        _write_json(POSTED_FILE, posted)


# -------------------------------------------------------------------- scan


async def run_cycle(bot, post: bool = True) -> dict:
    """One scan. With post=False nothing is posted or remembered (dry run). Returns a report."""
    global _lock
    if _lock is None:
        _lock = asyncio.Lock()
    async with _lock:  # a manual /feedscan never overlaps the timed scan
        return await _run_cycle(bot, post)


async def _run_cycle(bot, post: bool) -> dict:
    report = {"posted_mode": post, "charts": [], "searches": [], "found": 0, "details": 0, "feeds": []}
    utils.LAST_WARNINGS.clear()
    posted = _load_posted()

    ids = await discover_universe_ids(report)
    t_now = time.time()
    fresh = [i for i in ids if not _should_skip(i, t_now)]  # skip games that are too old / already ruled out
    to_fetch = list(dict.fromkeys(fresh + _pending_ids(t_now)))  # plus last scan's unchecked matches
    games = await fetch_game_details(to_fetch)
    now = datetime.now(timezone.utc)
    _note_games(games, now)
    report.update(found=len(ids), details=len(games), skipped=len(ids) - len(fresh))
    print(f"[feed] {report['variant']}: found {len(ids)} games, {len(ids) - len(fresh)} skipped, {len(games)} with details")

    per_feed = []  # (feed, channel key, matches)
    for feed in FEEDS:
        key = str(feed["channel_id"])
        seen = {str(x) for x in posted.get(key, [])}
        per_feed.append((feed, key, pick_games(games, feed, seen, now)))

    # check candidates in parallel, taking turns between channels so each gets a share; answers are cached 24h
    candidates = _interleave([matches for _, _, matches in per_feed])
    links_by_id = {}  # universe id -> links (only games that have a Discord)
    budget = _Budget()
    await _precheck(candidates, links_by_id, budget)
    _update_pending(candidates, budget.unchecked)

    selected = []  # (feed entry, channel key, game)
    sources = []  # (feed entry, channel key, matches), for the top-up below
    for feed, key, matches in per_feed:
        chosen = _pick_with_discord(matches, links_by_id)
        entry = {
            "channel_id": feed["channel_id"],
            "matches_total": len(matches),
            "matches": [(g.get("name", "?"), g.get("playing", 0)) for g in matches[:5]],
            "with_discord": len(chosen),
            "posted": [],
            "errors": [],
        }
        report["feeds"].append(entry)
        sources.append((entry, key, matches))
        selected += [(entry, key, g) for g in chosen]
        print(f"[feed] channel {key}: {len(matches)} new match(es), {len(chosen)} to post")

    if not REQUIRE_DISCORD and len(selected) < MIN_POSTS_PER_SCAN:
        _top_up(selected, sources)

    used = MAX_DISCORD_CHECKS - budget.checks
    print(
        f"[feed] discord check: {used} checked, {budget.found} found, {budget.cached} cached, "
        f"{budget.known_none} known none, {budget.limited} cut short by rate limit, {len(_pending)} waiting"
    )
    report["discord_check"] = (used, budget.found, budget.limited, budget.cached, budget.known_none, len(_pending))

    if post and selected:
        unique = list({g["id"]: g for _, _, g in selected}.values())
        datas = await build_game_data_batch(unique)  # full link lookup, mostly cached by now
        for uid, d in datas.items():
            if d["links"].get("discord"):
                _remember_discord(uid, d["links"])
        await _post_all(bot, selected, datas, posted)

    _save_discord_cache()
    _save_never()
    report["warnings"] = list(utils.LAST_WARNINGS)
    return report


def format_report(report: dict) -> str:
    mode = "posted" if report["posted_mode"] else "dry run, nothing posted"
    lines = [f"**Feed scan** ({mode})"]
    charts = ", ".join(f"{v} {ns} sorts → {n}" for v, ns, n in report["charts"])
    lines.append("Charts: " + (charts or "none"))
    if report["searches"]:
        lines.append("Searches: " + ", ".join(f"{k} {n}" for k, n in report["searches"]))
    lines.append(f"Games found: {report['found']} ({report.get('skipped', 0)} skipped as known-bad, details for {report['details']})")
    lines.append("Pacing: " + utils.gate_report())
    if report.get("discord_check"):
        c, ok, lim, cached, none, waiting = report["discord_check"]
        lines.append(
            f"Discord: {c} checked, {ok} found, {cached} cached, {none} known none, "
            f"{lim} rate limited, {waiting} waiting"
        )
    for f in report["feeds"]:
        line = f"#…{str(f['channel_id'])[-4:]}: {f['matches_total']} match(es), {f['with_discord']} with Discord"
        if f.get("topped_up"):
            line += f" (+{f['topped_up']} without)"
        if f["matches"]:
            line += " → " + ", ".join(f"{n} ({c} CCU)" for n, c in f["matches"][:3])
        if f["posted"]:
            line += " | posted: " + ", ".join(f["posted"])
        if f["errors"]:
            line += " | errors: " + "; ".join(f["errors"])
        lines.append(line)
    if report.get("warnings"):
        lines.append("Warnings:\n" + "\n".join(report["warnings"][:8]))
    return "\n".join(lines)[:1900]


def start_feed(bot):
    @tasks.loop(seconds=SCAN_GAP_SECONDS)
    async def feed_loop():
        try:
            await run_cycle(bot)
        except Exception:
            traceback.print_exc()

    @feed_loop.before_loop
    async def _wait_ready():
        await bot.wait_until_ready()
        await utils.load_emojis(bot)  # so the very first post already has the custom emojis

    feed_loop.start()
