"""Auto game feed: scans Roblox for games that match a channel's CCU / visits / age ranges and
posts them (same card as /log, with the game's screenshots) - ONLY if the game or its group has a
Discord link.

How it stays under Roblox's rate limits (utils.py does the pacing):
  * every scan has a TIME BOX instead of a request count: workers keep pulling the next chart sort /
    keyword from an endless rotation until the time is up, so the bot automatically does as many
    searches as Roblox currently allows - and no more.
  * each Roblox API has its own adaptive speed limit (halves on a 429, creeps up while all is well),
    and a 429 pauses that whole API, so one limit hit can't snowball into hundreds more.
  * sort lists are cached, one scan never re-reads the same thing twice, and games that can never
    match (too old / too many visits) are never asked about again.
"""

import asyncio
import itertools
import json
import math
import os
import random
import time
import traceback
import uuid
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import quote

import aiohttp
import discord

import utils
from utils import GameView, RateLimited, build_game_data_batch, collect_links, parse_iso, request_json, safe_json, warn

# ------------------------------------------------------------------ config
# Every feed needs a "channel_id" and AT LEAST ONE filter below; a game must pass all the filters
# a feed has. Leave a filter out to ignore it.
#   "ccu":      (min, max)  players right now, inclusive
#   "visits":   (min, max)  total visits, inclusive
#   "days_old": (min, max)  game age in days, inclusive
#   "keywords": ["a", "b"]  the game name contains ANY of these (capitals never matter, "+1" works too)
# A game is only ever posted if it has a Discord link on the GAME or its GROUP.
FEEDS = [
 {"channel_id": 1574613976262901871, "ccu": (300, 2000), "visits": (0, 2_500_000), "days_old": (0, 60)},
 {"channel_id": 1574613942636908634, "ccu": (20, 1000), "visits": (0, 1_500_000), "days_old": (0, 60)},
 {"channel_id": 1574736478959829053, "ccu": (10,1000), "visits": (0,1000000), "keywords": ["+1"], "days_old": (0,60)},
 {"channel_id": 1574736511314690208, "ccu": (10,1000), "visits": (0,1500000), "keywords": ["ragdoll"], "days_old": (0,60)},
]
FILTERS = ("ccu", "visits", "days_old", "keywords")

# ------------------------------------------------------------------ prompts
# Extra container under every game posted in a channel. channel_id -> text.
# You can use <game_name> and <game_link> in the text; they are replaced for each game.
# Leave a channel out, or write "" , and its games get no extra container.
PROMPTS = {
    1574613976262901871: "``*Hey there! Nice to meet you! ^ ^\nI'm reaching out from Ape Studios, are you by any chance, open to selling full game or % equity shares of <game_name>?*\n\n**Game link:** <game_link>\n**Studio Portfolio:** https://apestudios.gg/``",
    1574613942636908634: "``*Hey there! Nice to meet you! ^ ^\nI'm reaching out from NiteGames, are you by any chance, open to selling full game or % equity shares of <game_name>?*\n\n**Game link:** <game_link>\n**Studio Portfolio:** https://www.nitegameslab.com/``",
    1574736478959829053: "``*Hey there! Nice to meet you!\nYour game meets my interest, by any chance are you open to selling full game or % equity shares maybe? Let me know if you have any questions in mind!*\nGame link: <game_link>``",
    1574736511314690208: "``*Hey there! Nice to meet you!\nYour game meets my interest, by any chance are you open to selling full game or % equity shares maybe? Let me know if you have any questions in mind!*\nGame link: <game_link>``",
    # Example:
    # 123456789012345678: "Hey! I saw <game_name> (<game_link>) and I'd love to talk about a partnership.",
}


def _validate_feeds():
    seen_channels = set()
    for feed in FEEDS:
        cid = feed.get("channel_id")
        if not isinstance(cid, int) or isinstance(cid, bool):
            raise ValueError(f"FEEDS entry needs an integer channel_id: {feed}")
        if cid in seen_channels:
            raise ValueError(f"FEEDS: channel {cid} is listed twice (merge the two entries)")
        seen_channels.add(cid)
        unknown = set(feed) - {"channel_id", *FILTERS}
        if unknown:
            raise ValueError(f"FEEDS {cid}: unknown setting(s) {sorted(unknown)}")
        if "keywords" in feed:  # cleaned BEFORE the filter check below: blank keywords must not become 'match everything'
            kw = feed["keywords"]
            if isinstance(kw, str):  # "word" -> ["word"]; "" -> nothing
                kw = [kw]
            words = tuple(dict.fromkeys(k.strip().casefold() for k in (kw or ()) if isinstance(k, str) and k.strip()))
            if words:
                feed["keywords"] = words
            elif kw:  # they wrote something, but nothing usable
                raise ValueError(f"FEEDS {cid}: 'keywords' has no usable words")
            else:  # empty = no keyword filter
                del feed["keywords"]
        for name in ("ccu", "visits", "days_old"):
            if name in feed:
                rng = feed[name]
                ok = (
                    isinstance(rng, (tuple, list))
                    and len(rng) == 2
                    and all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in rng)
                    and rng[0] <= rng[1]
                )
                if not ok:
                    raise ValueError(f"FEEDS {cid}: '{name}' must be (min, max) with min <= max, got {rng!r}")
        if not any(feed.get(f) for f in FILTERS):
            raise ValueError(f"FEEDS {cid}: add at least one of {', '.join(FILTERS)}")


_validate_feeds()
print(f"[feed] active channels: {[f['channel_id'] for f in FEEDS]}")  # proves which FEEDS this process runs
FEED_KEYWORDS = [k for feed in FEEDS for k in feed.get("keywords", ())]


# --- scanning speed (the pacing per Roblox API lives in utils.py: _GATES)
SCAN_GAP_SECONDS = 3  # pause between scans (the next scan starts this long after the last one ENDS)
DISCOVERY_SECONDS = 20  # each scan reads charts + searches for this long, then moves on
EXPLORE_WORKERS = 4  # chart sorts read at the same time
SEARCH_WORKERS = 3  # keyword searches running at the same time
MAX_PAUSE = 8  # a worker leaves the scan if its API is paused longer than this (after a 429)
SORT_LIST_TTL = 30 * 60  # a chart variant's list of sorts is reused this long
MAX_SORTS = 60  # sorts read per chart variant
DISCOVERY_USES_COOKIE = False  # True = send your Roblox cookie with chart/search requests too.
# Off by default (safest). Turn on only if you're limited a lot: Roblox may then count the requests
# against your account instead of the server's shared IP.

POSTS_PER_CYCLE = 25  # max new games posted per channel per scan
POST_DELAY = 0.2  # seconds between Discord posts to the same channel
MAX_REMEMBERED = 5000  # posted games remembered per channel

DETAILS_CHUNK = 50  # Roblox rejects more than 50 universe IDs per request
DETAILS_REQUEST_BUDGET = 200  # max details requests per scan
DETAILS_CONCURRENCY = 6  # details requests at the same time
MAX_DISCORD_CHECKS = 300  # games checked for a Discord link per scan
CHECK_SECONDS = 30  # ...and the checking stops after this long (the rest is retried next scan)
CHECK_WORKERS = 8  # Discord checks running at the same time
STRIKE_LIMIT = 15  # this many failed/rate-limited checks in a row ends the scan's checking
NO_DISCORD_TTL = 6 * 3600  # a game found without a Discord link is not re-checked for this long
HAS_DISCORD_TTL = 24 * 3600  # a Discord link found for a game is reused for this long
PENDING_TTL = 30 * 60  # matches that couldn't be checked yet are retried this long
MAX_PENDING = 1000

DISCORD_TAGS = ("Game", "Group")  # where a Discord link must have been found for a game to be posted
EXPLORE_URL = "https://apis.roblox.com/explore-api/v1"
SEARCH_URL = "https://apis.roblox.com/search-api/omni-search"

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
PRIORITY_KEYWORDS = list(dict.fromkeys(k.casefold() for k in FEED_KEYWORDS + PRIORITY_KEYWORDS))  # your feed keywords get searched too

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


class _Rotation:
    """Endless shuffled rotation: every item gets a turn before any item repeats."""

    def __init__(self, items):
        self.items = list(items)
        self._queue = deque()

    def next(self):
        if not self._queue:
            self._queue.extend(random.sample(self.items, len(self.items)))
        return self._queue.popleft()


_variants = _Rotation(CHART_VARIANTS)
_priority = _Rotation(PRIORITY_KEYWORDS)
_general = _Rotation(SEARCH_KEYWORDS)
_search_turn = itertools.count()
_dead_variants = set()
_sort_cache = {}  # (device, country) -> (monotonic time, [sort ids])
_sort_queue = deque()  # ((device, country), sort id) still to read; carries over between scans
_sort_lock = None
_lock = None

_has_discord = {}  # universe id -> (epoch time, links)   games found WITH a Discord link
_no_discord = {}  # universe id -> epoch time             games found WITHOUT any Discord link
_pending = {}  # universe id -> epoch time first seen    matches not checked yet (rate limit / check budget)
_never = {}  # universe ids too old / too many visits for EVERY feed: they can never match again (ordered set)
_cache_dirty = False
_never_dirty = False

RECENT_TTL = 10 * 60  # /search may reuse games the feed saw this recently (instead of rediscovering them)
MAX_RECENT = 20000
_recent = {}  # universe id -> (monotonic time, game details dict) from the feed's latest scans


def recent_games() -> list:
    """Game details the feed fetched in the last RECENT_TTL seconds (used by /search; CCU may be a bit old)."""
    cutoff = time.monotonic() - RECENT_TTL
    return [g for t, g in _recent.values() if t >= cutoff]


def _remember_recent(games: list):
    now = time.monotonic()
    for g in games:
        if g.get("id") is not None:
            _recent[g["id"]] = (now, g)
    if len(_recent) > MAX_RECENT:  # drop the oldest entries
        for uid, _ in sorted(_recent.items(), key=lambda kv: kv[1][0])[: len(_recent) - MAX_RECENT]:
            del _recent[uid]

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


def _game_or_group(links):
    """The links restricted to Discord invites found on the game or its group (None if there are none)."""
    found = [(u, t) for u, t in (links or {}).get("discord", []) if t in DISCORD_TAGS]
    return {**links, "discord": found} if found else None


def _load_never():
    """Only trusted if the feed limits are not wider than when it was saved (else old rejects could be wrong)."""
    data = _read_json(NEVER_FILE)
    try:
        if data and MAX_AGE_DAYS <= data["max_age"] and MAX_VISITS <= data["max_visits"]:
            _never.update(dict.fromkeys(int(x) for x in data["ids"]))
    except (KeyError, TypeError, ValueError):
        pass
    print(f"[feed] loaded {len(_never)} permanently rejected games (they are skipped, saving requests)")


async def _save_never():
    global _never_dirty
    if _never_dirty:
        _never_dirty = False  # a failed write sets it again below
        ids = list(_never)[-300_000:]
        for old in list(_never)[:-300_000]:  # keep memory bounded too
            del _never[old]
        payload = {"max_age": MAX_AGE_DAYS, "max_visits": MAX_VISITS, "ids": ids}
        if not await asyncio.to_thread(_write_json, NEVER_FILE, payload):
            _never_dirty = True


def _load_discord_cache():
    """Reads the Discord cache from disk so a restart doesn't throw it away.
    Games whose only Discord was the owner's profile are dropped: they no longer count."""
    data = _read_json(DISCORD_CACHE_FILE)
    if not isinstance(data, dict):
        return
    now = time.time()
    for k, v in (data.get("has") or {}).items():
        try:
            links = _game_or_group(v["links"])
            if links and now - v["t"] < HAS_DISCORD_TTL:
                _has_discord[int(k)] = (v["t"], links)
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
    for k, t in (data.get("none") or {}).items():
        try:
            if now - t < NO_DISCORD_TTL:
                _no_discord[int(k)] = t
        except (TypeError, ValueError):
            continue
    print(f"[feed] loaded Discord cache: {len(_has_discord)} with Discord, {len(_no_discord)} without")


async def _save_discord_cache():
    global _cache_dirty
    if not _cache_dirty:
        return
    _cache_dirty = False  # a failed write sets it again below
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
    if not await asyncio.to_thread(_write_json, DISCORD_CACHE_FILE, payload):
        _cache_dirty = True


def _load_posted() -> dict:
    data = _read_json(POSTED_FILE)
    return data if isinstance(data, dict) else {}


_posted = _load_posted()  # channel id (str) -> [universe ids]; kept in memory, saved after each post


def _remember_discord(uid, links):
    global _cache_dirty
    links = _game_or_group(links)
    if links:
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
        name = (g.get("name") or "").casefold()  # keywords are stored casefolded, so Ragdoll == ragdoll == RAGDOLL
        if not any(k in name for k in feed["keywords"]):
            return False
    return True


def _should_skip(uid) -> bool:
    """True only for games that can NEVER match again (too old / too many visits for every feed).
    Everything else is fetched again on every scan: CCU moves, so a game that fit no channel a minute
    ago may fit one now."""
    return uid in _never


def _note_games(aged: list):
    """After a details lookup: remember the games that are permanently hopeless."""
    global _never_dirty
    for g, age in aged:
        if age > MAX_AGE_DAYS or g.get("visits", 0) > MAX_VISITS:
            _never[g["id"]] = None
            _never_dirty = True


# --------------------------------------------------------------- discovery


def _walk(obj):
    """Yields every dict inside a JSON structure (iterative: no recursion limit, no generator chains)."""
    stack = [obj]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            yield cur
            stack.extend(v for v in cur.values() if isinstance(v, (dict, list)))
        elif isinstance(cur, list):
            stack.extend(v for v in cur if isinstance(v, (dict, list)))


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
        variant = _variants.next()
        if variant not in _dead_variants:
            return variant
    return CHART_VARIANTS[0]


def _next_keyword() -> str:
    """Every 3rd search is a "new game" word, the rest rotate through the general list."""
    return _priority.next() if next(_search_turn) % 3 == 0 else _general.next()


def _discovery_headers():
    return utils._cookie_headers() if DISCOVERY_USES_COOKIE else None


async def _sort_ids_for(variant, qs: str):
    """The sorts of one chart variant, cached. None if Roblox couldn't be asked right now."""
    hit = _sort_cache.get(variant)
    if hit and time.monotonic() - hit[0] < SORT_LIST_TTL:
        return hit[1]
    sorts = await safe_json(f"{EXPLORE_URL}/get-sorts?{qs}", "explore-sorts", _discovery_headers(), retries=1)
    if sorts is None:  # temporary failure: use the old list if there is one, else the basics
        return hit[1] if hit else FALLBACK_SORTS
    ids = _game_sort_ids(sorts)[:MAX_SORTS]
    if not ids:
        if variant != CHART_VARIANTS[0]:
            _dead_variants.add(variant)  # this device/country gives nothing, stop asking
        return []
    _sort_cache[variant] = (time.monotonic(), ids)
    return ids


async def _next_sort_task(session_id: str):
    """The next (variant, sort id) to read. When the queue runs dry the next chart variant is loaded."""
    global _sort_lock
    if _sort_lock is None:
        _sort_lock = asyncio.Lock()
    async with _sort_lock:
        for _ in range(len(CHART_VARIANTS)):
            if _sort_queue:
                break
            variant = _next_variant()
            device, country = variant
            ids = await _sort_ids_for(variant, f"sessionId={session_id}&device={device}&country={country}")
            _sort_queue.extend((variant, s) for s in random.sample(ids, len(ids)))
        return _sort_queue.popleft() if _sort_queue else None


async def _explore_worker(deadline: float, session_id: str, found: list, report: dict):
    """Reads chart sorts one after another until the scan's time is up."""
    while time.monotonic() < deadline and utils.gate_penalty("explore") < MAX_PAUSE:
        task = await _next_sort_task(session_id)
        if task is None:
            return
        (device, country), sort_id = task
        url = (
            f"{EXPLORE_URL}/get-sort-content?sessionId={session_id}&device={device}"
            f"&country={country}&sortId={quote(sort_id)}"
        )
        content = await safe_json(url, f"sort:{sort_id}", _discovery_headers(), retries=1)
        if content is None:
            report["sorts_failed"] += 1
            continue
        ids = _universe_ids(content)
        found.extend(ids)
        stats = report["charts"].setdefault(f"{device}/{country}", [0, 0])
        stats[0] += 1
        stats[1] += len(ids)


async def _search_worker(deadline: float, session_id: str, found: list, report: dict):
    """Runs keyword searches one after another until the scan's time is up."""
    while time.monotonic() < deadline and utils.gate_penalty("search") < MAX_PAUSE:
        kw = _next_keyword()
        url = f"{SEARCH_URL}?searchQuery={quote(kw)}&sessionId={session_id}&pageType=all"
        result = await safe_json(url, f"search:{kw}", _discovery_headers(), retries=1)
        if result is None:
            report["searches_failed"] += 1
            continue
        ids = _universe_ids(result)
        found.extend(ids)
        report["searches"] += 1
        report["search_games"] += len(ids)


async def discover_universe_ids(report: dict) -> list:
    """Universe IDs from chart sorts and keyword searches, read side by side for DISCOVERY_SECONDS."""
    deadline = time.monotonic() + DISCOVERY_SECONDS
    session_id = str(uuid.uuid4())  # one per scan, like a real browser session
    found = []
    tasks = [
        asyncio.ensure_future(_explore_worker(deadline, session_id, found, report)) for _ in range(EXPLORE_WORKERS)
    ] + [asyncio.ensure_future(_search_worker(deadline, session_id, found, report)) for _ in range(SEARCH_WORKERS)]
    # A worker can be stuck waiting out a 429 pause: give them a little time past the deadline, then stop them.
    _done, pending = await asyncio.wait(tasks, timeout=DISCOVERY_SECONDS + 15)
    for t in pending:
        t.cancel()
    for r in await asyncio.gather(*tasks, return_exceptions=True):
        if isinstance(r, Exception) and not isinstance(r, asyncio.CancelledError):
            warn(f"[discovery] worker crashed: {r!r}")
    ids = []
    for v in found:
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
        warn(f"[game-details] HTTP {e.status}")
    except Exception as e:
        warn(f"[game-details] failed: {e!r}")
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


def _with_ages(games: list, now: datetime) -> list:
    """[(game, age in days)] - the age is worked out once per game, not once per channel."""
    out = []
    for g in games:
        if g.get("id") is None:
            continue
        try:
            out.append((g, _age_days(g["created"], now)))
        except (KeyError, TypeError, ValueError):
            continue
    return out


def pick_games(aged: list, feed: dict, seen: set) -> list:
    """Games that fit this channel's ranges and weren't posted there yet, highest CCU first.
    Every game is tested against every channel, so one game can go to several channels."""
    picks = [g for g, age in aged if str(g["id"]) not in seen and _matches(g, feed, age)]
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
    deadline: float = 0.0
    found: int = 0
    failed: int = 0
    strikes: int = 0
    known_none: int = 0
    cached: int = 0
    unchecked: set = field(default_factory=set)


async def _check_game(g: dict, links_by_id: dict, budget: _Budget):
    """Quick Discord check (game, then its group) of one game, cached for 24h.
    A failed or rate-limited lookup never counts as 'no Discord': the game goes on the retry
    list and is checked again next scan."""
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
    if budget.checks <= 0 or budget.strikes >= STRIKE_LIMIT or time.monotonic() > budget.deadline:
        budget.unchecked.add(uid)
        return
    budget.checks -= 1
    links = await collect_links(g, quick=True, owner_links=False)
    if links["discord"]:
        links_by_id[uid] = links
        _remember_discord(uid, links)
        budget.found += 1
        budget.strikes = 0
    elif not links["complete"]:
        budget.failed += 1
        budget.strikes += 1
        budget.unchecked.add(uid)
    else:
        budget.strikes = 0
        _remember_none(uid)


async def _precheck(candidates: list, links_by_id: dict, budget: _Budget):
    """Checks many candidate games at once (CHECK_WORKERS at a time)."""
    sem = asyncio.Semaphore(CHECK_WORKERS)

    async def worker(g):
        async with sem:
            await _check_game(g, links_by_id, budget)

    results = await asyncio.gather(*(worker(g) for g in candidates), return_exceptions=True)
    for g, r in zip(candidates, results):
        if isinstance(r, Exception):
            warn(f"[discord-check] {g.get('id')}: {r!r}")
            budget.unchecked.add(g["id"])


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
    """The first POSTS_PER_CYCLE matches that have a Discord link on the game or its group."""
    return [g for g in matches if g["id"] in links_by_id][:POSTS_PER_CYCLE]


# ----------------------------------------------------------------- posting


async def send_game(bot, channel_id: int, data: dict):
    channel = bot.get_channel(channel_id) or await bot.fetch_channel(channel_id)
    if not hasattr(channel, "send"):
        raise RuntimeError(f"channel {channel_id} can't receive messages")
    prompt = PROMPTS.get(channel_id, "")
    await channel.send(view=GameView(data, prompt=prompt), allowed_mentions=discord.AllowedMentions.none())


async def _post_all(bot, selected: list, datas: dict):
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
            if not _game_or_group(data["links"]):
                continue  # the full lookup found no game/group Discord after all: never post it
            try:
                await send_game(bot, entry["channel_id"], data)
            except Exception as e:
                print(f"[feed] failed to post {game.get('id')} to {key}: {e}")
                entry["errors"].append(str(e)[:80])
                continue
            entry["posted"].append(game.get("name", "?"))
            _posted[key] = (list(_posted.get(key, [])) + [game["id"]])[-MAX_REMEMBERED:]
            await asyncio.sleep(POST_DELAY)

    try:
        await asyncio.gather(*(post_channel(k, items) for k, items in by_channel.items()))
    finally:
        await asyncio.to_thread(_write_json, POSTED_FILE, {k: list(v) for k, v in _posted.items()})


# -------------------------------------------------------------------- scan


async def run_cycle(bot, post: bool = True) -> dict:
    """One scan. With post=False nothing is posted or remembered (dry run). Returns a report."""
    global _lock
    if _lock is None:
        _lock = asyncio.Lock()
    async with _lock:  # a manual /feedscan never overlaps the timed scan
        return await _run_cycle(bot, post)


async def _run_cycle(bot, post: bool) -> dict:
    report = {
        "posted_mode": post, "charts": {}, "sorts_failed": 0, "searches": 0, "searches_failed": 0,
        "search_games": 0, "found": 0, "details": 0, "feeds": [],
    }
    utils.LAST_WARNINGS.clear()

    ids = await discover_universe_ids(report)
    t_now = time.time()
    fresh = [i for i in ids if not _should_skip(i)]  # only games that can never match again are skipped
    to_fetch = list(dict.fromkeys(fresh + _pending_ids(t_now)))  # plus last scan's unchecked matches
    games = await fetch_game_details(to_fetch)
    _remember_recent(games)
    now = datetime.now(timezone.utc)
    aged = _with_ages(games, now)
    _note_games(aged)
    sorts_read = sum(n for n, _ in report["charts"].values())
    report.update(found=len(ids), details=len(games), skipped=len(ids) - len(fresh))
    print(
        f"[feed] read {sorts_read} sorts + {report['searches']} searches "
        f"({report['sorts_failed'] + report['searches_failed']} failed): found {len(ids)} games, "
        f"{len(ids) - len(fresh)} skipped (can never match), {len(games)} with details | pacing {utils.gate_report()}"
    )

    per_feed = []  # (feed, channel key, matches)
    for feed in FEEDS:
        key = str(feed["channel_id"])
        seen = {str(x) for x in _posted.get(key, [])}
        per_feed.append((feed, key, pick_games(aged, feed, seen)))

    # check candidates in parallel, taking turns between channels so each gets a share; answers are cached 24h
    candidates = _interleave([matches for _, _, matches in per_feed])
    links_by_id = {}  # universe id -> links (only games that have a Discord on the game or group)
    budget = _Budget(deadline=time.monotonic() + CHECK_SECONDS)
    await _precheck(candidates, links_by_id, budget)
    _update_pending(candidates, budget.unchecked)

    selected = []  # (feed entry, channel key, game)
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
        selected += [(entry, key, g) for g in chosen]
        print(f"[feed] channel {key}: {len(matches)} new match(es), {len(chosen)} with Discord to post")

    used = MAX_DISCORD_CHECKS - budget.checks
    print(
        f"[feed] discord check: {used} checked, {budget.found} found, {budget.cached} cached, "
        f"{budget.known_none} known none, {budget.failed} failed/rate limited, {len(_pending)} waiting"
    )
    report["discord_check"] = (used, budget.found, budget.failed, budget.cached, budget.known_none, len(_pending))

    if post and selected:
        unique = list({g["id"]: g for _, _, g in selected}.values())
        datas = await build_game_data_batch(unique, owner_links=False)  # full link lookup, mostly cached by now
        for uid, d in datas.items():
            if _game_or_group(d["links"]):
                _remember_discord(uid, d["links"])
            elif uid in links_by_id:  # the full lookup failed this time, but the quick check had found one
                d["links"] = links_by_id[uid]
        await _post_all(bot, selected, datas)

    await _save_discord_cache()
    await _save_never()
    report["warnings"] = list(utils.LAST_WARNINGS)
    return report


def format_report(report: dict) -> str:
    mode = "posted" if report["posted_mode"] else "dry run, nothing posted"
    lines = [f"**Feed scan** ({mode})"]
    sorts = sum(n for n, _ in report["charts"].values())
    games = sum(g for _, g in report["charts"].values())
    lines.append(
        f"Charts: {sorts} sorts over {len(report['charts'])} variants → {games} games"
        + (f" ({report['sorts_failed']} failed)" if report["sorts_failed"] else "")
    )
    lines.append(
        f"Searches: {report['searches']} → {report['search_games']} games"
        + (f" ({report['searches_failed']} failed)" if report["searches_failed"] else "")
    )
    lines.append(f"Games found: {report['found']} ({report.get('skipped', 0)} skipped as can-never-match, details for {report['details']})")
    lines.append("Pacing: " + utils.gate_report())
    if report.get("discord_check"):
        c, ok, bad, cached, none, waiting = report["discord_check"]
        lines.append(
            f"Discord: {c} checked, {ok} found, {cached} cached, {none} known none, "
            f"{bad} failed/rate limited, {waiting} waiting"
        )
    for f in report["feeds"]:
        line = f"#…{str(f['channel_id'])[-4:]}: {f['matches_total']} match(es), {f['with_discord']} with Discord"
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


async def _feed_loop(bot):
    """A plain loop (not tasks.loop): tasks.loop starts the next scan right away when a scan ran
    longer than the interval, which meant scans ran back to back with NO pause."""
    await bot.wait_until_ready()
    await utils.load_emojis(bot)  # so the very first post already has the custom emojis
    while True:
        try:
            await run_cycle(bot)
        except asyncio.CancelledError:
            raise
        except Exception:
            traceback.print_exc()
        await asyncio.sleep(SCAN_GAP_SECONDS)


def start_feed(bot) -> asyncio.Task:
    """Starts the endless scan loop. Keep the returned task (main.py cancels it on shutdown)."""
    return asyncio.get_running_loop().create_task(_feed_loop(bot), name="feed-loop")
