"""Auto game feed: every few minutes the bot looks for Roblox games that match a
channel's CCU / visits / age ranges and posts them (same layout as /log, no attachments)."""

import asyncio
import json
import os
import random
import re
import time
import traceback
import uuid
from datetime import datetime, timezone
from urllib.parse import quote

import aiohttp
from discord.ext import tasks

import utils
from utils import GameLogView, RateLimited, _safe_json, build_game_data_batch

# ------------------------------------------------------------------ config
# Each feed uses inclusive (min, max) ranges.
FEEDS = [
    {"channel_id": 1573326648265150634, "ccu": (20, 100),    "visits": (0, 100_000),   "days_old": (0, 30)},
    {"channel_id": 1573326685388939274, "ccu": (100, 500),  "visits": (0, 500_000), "days_old": (0, 60)},
    {"channel_id": 1573326748303499294, "ccu": (500, 10000), "visits": (0, 2_500_000), "days_old": (0, 60)},
]

SCAN_GAP_SECONDS = 10       # pause between scans (the next scan starts this long after the last one ENDS)
POSTS_PER_CYCLE = 10        # max new games posted per channel per scan
MAX_SORTS = 30              # chart sorts read per variant (Roblox caps each sort at ~100 games, so more sorts = more games)
KEYWORDS_PER_CYCLE = 12     # general keyword searches per scan (rotates through SEARCH_KEYWORDS)
PRIORITY_PER_CYCLE = 4      # "new game" searches per scan (rotates through PRIORITY_KEYWORDS)
VARIANTS_PER_SCAN = 3       # chart variants (device/country) read in parallel each scan
SORT_CONCURRENCY = 6        # chart sorts read at the same time (utils.py paces each API on its own)
SEARCH_CONCURRENCY = 3      # keyword searches running at the same time
POST_DELAY = 0.3            # seconds between Discord posts
RATE_LIMIT_COOLDOWN = 60    # after search gets a 429 it still can't recover, skip searches this long; doubles each repeat
MAX_COOLDOWN = 300          # ...but never longer than 5 minutes (it used to grow to 1 hour)
REQUIRE_DISCORD = False     # True = ONLY post games that have a Discord link
MIN_POSTS_PER_SCAN = 3      # aim for at least this many posts per scan (one scan per minute); see REQUIRE_DISCORD
MAX_DISCORD_CHECKS = 150    # games checked for a Discord link per scan
CHECK_WORKERS = 8           # Discord checks running at the same time
STRIKE_LIMIT = 10           # this many rate-limited checks in a row ends the scan's checking
CHECK_DELAY = 0             # utils.py paces the requests now
NO_DISCORD_TTL = 24 * 3600  # a game found without any Discord link is not re-checked for this long
HAS_DISCORD_TTL = 24 * 3600  # a Discord link found for a game is reused for this long
PENDING_TTL = 30 * 60       # matches that couldn't be checked yet (rate limit / check budget) are retried this long
DETAILS_CHUNK = 50          # Roblox rejects more than 50 universe IDs per request
NONMATCH_TTL_NEW = 120      # a game under 3 days old that matches no feed yet is looked at again after this many seconds
NONMATCH_TTL = 600          # older games that match no feed yet: looked at again after this many seconds
MAX_REMEMBERED = 2000       # posted games remembered per channel
# Used even if Roblox's list of sorts can't be read
FALLBACK_SORTS = ["top-trending", "up-and-coming", "top-playing-now", "top-revisited", "fun-with-friends"]

# Charts differ per device and country, so every scan reads a different variant and the
# bot sees many more games over time. A variant that returns nothing is skipped from then on.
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

# Words that often show up in the titles of brand-new games; a couple are searched every scan
PRIORITY_KEYWORDS = [
    "new", "[new]", "update", "[update]", "beta", "alpha", "early access", "release", "just released",
    "new game", "2026", "codes", "free", "v1", "demo", "test", "playtest", "wip", "unreleased",
    "launch", "official", "grand opening", "day 1", "soon", "fresh",
]

SEARCH_KEYWORDS = [
    # Roblox staples
    'simulator', 'tycoon', 'obby', 'tower defense', 'rng', 'idle', 'clicker', 'incremental', 'merge', 'anime', 'brainrot', 'grow', 'steal', 'pet', 'egg hatch', 'gacha', 'lucky block', 'luck', 'spin', 'trading', 'collect', 'upgrade', 'rebirth',
    # Action / fighting
    'battlegrounds', 'fighting', 'sword', 'swordfight', 'boxing', 'wrestling', 'martial arts', 'ninja', 'samurai', 'anime fighters', 'brawl', 'arena', 'pvp', 'duel', 'assassin', 'hunters', 'raid', 'boss', 'dungeon', 'gladiator', 'superhero',
    # Shooter / military
    'shooter', 'fps', 'gun', 'sniper', 'war', 'military', 'army', 'tank', 'plane', 'helicopter', 'battle royale', 'zombie', 'apocalypse',
    # Adventure / RPG
    'rpg', 'adventure', 'quest', 'fantasy', 'medieval', 'kingdom', 'dragon', 'magic', 'wizard', 'knight', 'loot', 'treasure', 'legend', 'heroes',
    # Open world / sandbox
    'open world', 'sandbox', 'building', 'build', 'craft', 'mining', 'survival', 'island', 'castle', 'base',
    # Horror / mystery
    'horror', 'scary', 'backrooms', 'haunted', 'ghost', 'creepy', 'monster', 'nightmare', 'scp', 'murder mystery', 'escape', 'mystery', 'detective', 'story',
    # Social / roleplay
    'roleplay', 'hangout', 'social', 'avatar', 'dress up', 'fashion', 'hair', 'family', 'school', 'city', 'town', 'house', 'cafe', 'restaurant', 'hotel', 'camping', 'vacation', 'beach', 'party', 'dance', 'music', 'concert', 'karaoke',
    # Casual / party
    'party games', 'minigames', 'obstacle', 'parkour', 'tag', 'hide and seek', 'prop hunt', 'color block', 'squid game', 'floor is lava', 'trivia', 'quiz',
    # Sports
    'sports', 'soccer', 'football', 'basketball', 'baseball', 'volleyball', 'tennis', 'golf', 'hockey', 'skate', 'skateboard', 'bmx', 'bike', 'rugby', 'cricket', 'fishing', 'hunting',
    # Racing / vehicles
    'racing', 'driving', 'car', 'drift', 'truck', 'bus', 'train', 'motorcycle', 'boat', 'naval', 'pirate', 'ship', 'flying', 'flight', 'airport',
    # Jobs / sim life
    'farming', 'farm', 'garden', 'cooking', 'bakery', 'pizza', 'delivery', 'shop', 'store', 'supermarket', 'mall', 'factory', 'lumber', 'bee', 'lawn', 'cleaning', 'construction', 'hospital', 'police', 'prison', 'fire', 'firefighter', 'taxi',
    # Sci-fi
    'space', 'alien', 'robot', 'mech', 'cyberpunk', 'futuristic', 'galaxy', 'planet', 'laser',
    # Strategy / puzzle / learning
    'strategy', 'puzzle', 'maze', 'logic', 'escape room', 'card', 'board game', 'chess', 'math', 'learn', 'typing', 'coding', 'education', 'drawing', 'art',
    # Creatures / themes
    'dinosaur', 'shark', 'cat', 'dog', 'slime', 'tamer', 'creature', 'wolf', 'bear', 'fox', 'bunny', 'fantasy pets',
    # Settings / seasons
    'western', 'cowboy', 'desert', 'ocean', 'jungle', 'winter', 'christmas', 'halloween', 'summer',
    # Fresh games (new titles often use these)
    'new', 'update', '[new]', '[update]', 'beta', 'alpha', 'early access', 'release', 'codes', 'free',
]
random.shuffle(SEARCH_KEYWORDS)  # different order after each restart, so every keyword gets its turn

POSTED_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "posted_games.json")
_keyword_cursor = 0
_priority_cursor = 0
_variant_cursor = 0
_dead_variants = set()
_lock = None
_search_pause_until = 0.0  # keyword searches are skipped until this monotonic time
_search_backoff = 0.0      # current cooldown length, grows while Roblox keeps saying 429

DISCORD_CACHE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "discord_cache.json")
_has_discord = {}   # universe id -> (epoch time, links)  games found WITH a Discord link
_no_discord = {}    # universe id -> epoch time           games found WITHOUT any Discord link
_pending = {}       # universe id -> (game, epoch time)   matches not checked yet (rate limit / check budget)
_cache_dirty = False

NEVER_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "never_cache.json")
MAX_AGE_DAYS = max(f["days_old"][1] for f in FEEDS)
MAX_VISITS = max(f["visits"][1] for f in FEEDS)
_never = set()      # universe ids too old / too many visits for EVERY feed: can never match again, never fetched again
_nonmatch = {}      # universe id -> epoch time to look again (matches no feed right now, but CCU moves)
_never_dirty = False


def _load_never():
    """Only trusted if the feed limits are not wider than when it was saved (else old rejects could be wrong)."""
    try:
        with open(NEVER_FILE) as fh:
            data = json.load(fh)
        if MAX_AGE_DAYS <= data["max_age"] and MAX_VISITS <= data["max_visits"]:
            _never.update(int(x) for x in data["ids"])
    except Exception:
        pass
    print(f"[feed] loaded {len(_never)} permanently rejected games (they are skipped, saving requests)")


def _save_never():
    global _never_dirty
    if not _never_dirty:
        return
    try:
        with open(NEVER_FILE, "w") as fh:
            json.dump({"max_age": MAX_AGE_DAYS, "max_visits": MAX_VISITS, "ids": list(_never)[-300_000:]}, fh)
        _never_dirty = False
    except Exception as e:
        print(f"[feed] couldn't save {NEVER_FILE}: {e}")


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
        except Exception:
            continue
        if age > MAX_AGE_DAYS or g.get("visits", 0) > MAX_VISITS:
            _never.add(uid)
            _nonmatch.pop(uid, None)
            _never_dirty = True
        elif not any(_matches(g, fd, age) for fd in FEEDS):
            _nonmatch[uid] = t + (NONMATCH_TTL_NEW if age < 3 else NONMATCH_TTL)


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


def _load_discord_cache():
    """Reads the 24h Discord cache from disk so a restart doesn't throw it away."""
    try:
        with open(DISCORD_CACHE_FILE) as f:
            data = json.load(f)
    except Exception:
        return
    now = time.time()
    for k, v in (data.get("has") or {}).items():
        if now - v["t"] < HAS_DISCORD_TTL:
            _has_discord[int(k)] = (v["t"], v["links"])
    for k, t in (data.get("none") or {}).items():
        if now - t < NO_DISCORD_TTL:
            _no_discord[int(k)] = t
    print(f"[feed] loaded Discord cache: {len(_has_discord)} with Discord, {len(_no_discord)} without")


def _save_discord_cache():
    global _cache_dirty
    if not _cache_dirty:
        return
    now = time.time()
    has = {u: e for u, e in _has_discord.items() if now - e[0] < HAS_DISCORD_TTL}
    none = {u: t for u, t in _no_discord.items() if now - t < NO_DISCORD_TTL}
    has = dict(sorted(has.items(), key=lambda kv: kv[1][0])[-3000:])    # keep the newest entries
    none = dict(sorted(none.items(), key=lambda kv: kv[1])[-10000:])
    _has_discord.clear()
    _has_discord.update(has)
    _no_discord.clear()
    _no_discord.update(none)
    try:
        with open(DISCORD_CACHE_FILE, "w") as f:
            json.dump({"has": {str(u): {"t": t, "links": l} for u, (t, l) in has.items()},
                       "none": {str(u): t for u, t in none.items()}}, f)
        _cache_dirty = False
    except Exception as e:
        print(f"[feed] couldn't save {DISCORD_CACHE_FILE}: {e}")


_load_discord_cache()
_load_never()


# --------------------------------------------------------------- discovery

def _walk_values(obj, key):
    """Collect every value stored under `key` anywhere in a JSON structure."""
    out = []

    def walk(o):
        if isinstance(o, dict):
            if key in o and isinstance(o[key], (int, str)):
                out.append(o[key])
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(obj)
    return out


def _game_sort_ids(obj):
    ids = []

    def walk(o):
        if isinstance(o, dict):
            sid = o.get("sortId")
            if isinstance(sid, str) and str(o.get("contentType", "Games")).lower() == "games":
                ids.append(sid)
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(obj)
    return list(dict.fromkeys(ids))


def _next_variant():
    global _variant_cursor
    for _ in range(len(CHART_VARIANTS)):
        variant = CHART_VARIANTS[_variant_cursor % len(CHART_VARIANTS)]
        _variant_cursor += 1
        if variant not in _dead_variants:
            return variant
    return CHART_VARIANTS[0]


def _next_keywords():
    """A couple of "new game" words plus a few general ones, rotating through both lists."""
    global _keyword_cursor, _priority_cursor
    picks = []
    for _ in range(min(PRIORITY_PER_CYCLE, len(PRIORITY_KEYWORDS))):
        picks.append(PRIORITY_KEYWORDS[_priority_cursor % len(PRIORITY_KEYWORDS)])
        _priority_cursor += 1
    for _ in range(min(KEYWORDS_PER_CYCLE, len(SEARCH_KEYWORDS))):
        picks.append(SEARCH_KEYWORDS[_keyword_cursor % len(SEARCH_KEYWORDS)])
        _keyword_cursor += 1
    return list(dict.fromkeys(picks))


async def _read_variant(session, device: str, country: str, report: dict) -> list:
    """All game sorts of one chart variant, read in parallel (utils.py paces the requests)."""
    base = "https://apis.roblox.com"
    qs = f"sessionId={uuid.uuid4()}&device={device}&country={country}"
    sorts = await _safe_json(session, f"{base}/explore-api/v1/get-sorts?{qs}", "explore-sorts")
    sort_ids = list(dict.fromkeys(_game_sort_ids(sorts) + FALLBACK_SORTS))[:MAX_SORTS]
    sem = asyncio.Semaphore(SORT_CONCURRENCY)

    async def read(sort_id):
        async with sem:
            content = await _safe_json(
                session, f"{base}/explore-api/v1/get-sort-content?{qs}&sortId={quote(sort_id)}", f"sort:{sort_id}"
            )
        return _walk_values(content, "universeId")

    results = await asyncio.gather(*(read(s) for s in sort_ids), return_exceptions=True)
    found = [v for r in results if isinstance(r, list) for v in r]
    report["charts"].append((f"{device}/{country}", len(sort_ids), len(found)))
    if not found and (device, country) != CHART_VARIANTS[0] and not utils.recently_rate_limited(60):
        _dead_variants.add((device, country))  # this device/country gives nothing, stop asking
    return found


async def _run_searches(session, report: dict) -> list:
    """Keyword searches, a few at a time. A 429 pauses searching for a short, capped time."""
    global _search_pause_until, _search_backoff
    if time.monotonic() < _search_pause_until:
        report["searches"].append(("(skipped)", f"cooling down {int(_search_pause_until - time.monotonic())}s"))
        return []
    sid = str(uuid.uuid4())
    sem = asyncio.Semaphore(SEARCH_CONCURRENCY)
    found = []

    async def one(kw):
        global _search_pause_until, _search_backoff
        async with sem:
            if time.monotonic() < _search_pause_until:
                return
            url = f"https://apis.roblox.com/search-api/omni-search?searchQuery={quote(kw)}&sessionId={sid}&pageType=all"
            try:
                result = await utils._request(session, url)
            except RateLimited as e:
                utils._warn(f"[search:{kw}] {e}")
                report["searches"].append((kw, "rate limited"))
                if time.monotonic() >= _search_pause_until:  # first one to fail sets the pause
                    _search_backoff = min((_search_backoff or RATE_LIMIT_COOLDOWN / 2) * 2, MAX_COOLDOWN)
                    _search_pause_until = time.monotonic() + _search_backoff
                    report["searches"].append(("(cooldown)", f"{int(_search_backoff)}s"))
                return
            except Exception as e:
                utils._warn(f"[search:{kw}] failed: {e}")
                report["searches"].append((kw, "failed"))
                return
        _search_backoff = 0.0  # a search went through, so the next 429 starts from the base cooldown
        values = _walk_values(result, "universeId")
        report["searches"].append((kw, len(values)))
        found.extend(values)

    await asyncio.gather(*(one(kw) for kw in _next_keywords()), return_exceptions=True)
    return found


async def discover_universe_ids(session, report: dict = None) -> list:
    """Universe IDs from several chart variants plus a batch of keyword searches, all at once."""
    report = report if report is not None else {}
    report.setdefault("charts", [])
    report.setdefault("searches", [])
    variants = []
    for _ in range(VARIANTS_PER_SCAN):
        v = _next_variant()
        if v not in variants:
            variants.append(v)
    report["variant"] = ", ".join(f"{d}/{c}" for d, c in variants)

    results = await asyncio.gather(
        *(_read_variant(session, d, c, report) for d, c in variants),
        _run_searches(session, report),
        return_exceptions=True,
    )
    ids = []
    for r in results:
        if not isinstance(r, list):
            continue
        for v in r:
            try:
                ids.append(int(v))
            except (TypeError, ValueError):
                pass
    return list(dict.fromkeys(ids))


async def _details_batch(session, ids: list, budget: dict, depth: int = 0) -> list:
    """One details request. If Roblox answers 400, split the batch in two and retry
    (isolates a bad ID), within a small request budget."""
    if budget["left"] <= 0:
        return []
    budget["left"] -= 1
    url = f"https://games.roblox.com/v1/games?universeIds={','.join(str(x) for x in ids)}"
    try:
        return (await utils._request(session, url)).get("data", [])
    except RateLimited as e:
        utils._warn(f"[game-details] {e}")
        budget["left"] = 0
    except aiohttp.ClientResponseError as e:
        if e.status == 400 and len(ids) > 1 and depth < 3:
            mid = len(ids) // 2
            return await _details_batch(session, ids[:mid], budget, depth + 1) + await _details_batch(
                session, ids[mid:], budget, depth + 1
            )
        if len(ids) > 1:
            utils._warn(f"[game-details] HTTP {e.status}")
    except Exception as e:
        utils._warn(f"[game-details] failed: {e}")
    return []


async def fetch_game_details(session, ids: list) -> list:
    """Live CCU / visits / created date for many games (50 per request, a few requests at once)."""
    budget = {"left": 80}
    sem = asyncio.Semaphore(4)

    async def one(chunk):
        async with sem:
            return await _details_batch(session, chunk, budget)

    parts = await asyncio.gather(
        *(one(ids[i : i + DETAILS_CHUNK]) for i in range(0, len(ids), DETAILS_CHUNK)), return_exceptions=True
    )
    return [g for p in parts if isinstance(p, list) for g in p]


# --------------------------------------------------------------- filtering

def _age_days(created: str, now: datetime) -> float:
    dt = datetime.fromisoformat(re.sub(r"\.\d+", "", created).replace("Z", "+00:00"))
    return (now - dt).total_seconds() / 86400


def _in_range(value, rng) -> bool:
    return rng[0] <= value <= rng[1]


def _matches(g: dict, feed: dict, age: float) -> bool:
    return (
        _in_range(g.get("playing", 0), feed["ccu"])
        and _in_range(g.get("visits", 0), feed["visits"])
        and _in_range(age, feed["days_old"])
    )


def pick_games(games: list, feed: dict, seen: set, now: datetime) -> list:
    """Games matching a feed's ranges that weren't posted there yet, highest CCU first."""
    picks = []
    for g in games:
        uid = g.get("id")
        if uid is None or str(uid) in seen:
            continue
        try:
            age = _age_days(g["created"], now)
        except Exception:
            continue
        if _matches(g, feed, age):
            picks.append(g)
    picks.sort(key=lambda g: g.get("playing", 0), reverse=True)
    return picks


# ----------------------------------------------------------- posted memory

def _load_posted() -> dict:
    try:
        with open(POSTED_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


def _save_posted(posted: dict):
    try:
        with open(POSTED_FILE, "w") as f:
            json.dump(posted, f)
    except Exception as e:
        print(f"[feed] couldn't save {POSTED_FILE}: {e}")


# ----------------------------------------------------------------- posting

async def send_game(bot, channel_id: int, data: dict):
    channel = bot.get_channel(channel_id) or await bot.fetch_channel(channel_id)
    await channel.send(view=GameLogView(data, [], image_urls=data.get("thumbs")))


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

    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
        ids = await discover_universe_ids(session, report)
        t_now = time.time()
        fresh = [i for i in ids if not _should_skip(i, t_now)]  # skip games that are too old / already ruled out
        games = await fetch_game_details(session, fresh)
        _note_games(games, datetime.now(timezone.utc))
        games = await _merge_pending(session, games)
        report["found"], report["details"], report["skipped"] = len(ids), len(games), len(ids) - len(fresh)
        print(f"[feed] {report['variant']}: found {len(ids)} games, {len(ids) - len(fresh)} skipped, {len(games)} with details")

        now = datetime.now(timezone.utc)
        selected = []  # (feed entry, channel key, game)
        links_by_id = {}  # universe id -> links (only games that have a Discord)
        budget = {"checks": MAX_DISCORD_CHECKS, "found": 0, "limited": 0, "strikes": 0, "known_none": 0, "cached": 0, "unchecked": {}}
        per_feed = []  # (feed, key, matches)
        for feed in FEEDS:
            key = str(feed["channel_id"])
            seen = {str(x) for x in posted.get(key, [])}
            per_feed.append((feed, key, pick_games(games, feed, seen, now)))

        # check candidates in parallel, taking turns between channels so each gets a share; answers are cached 24h
        candidates = _interleave([ms for _, _, ms in per_feed])
        await _precheck(session, candidates, links_by_id, budget)
        _update_pending(candidates, budget)
        sources = []  # (entry, key, matches) for the top-up below

        for feed, key, matches in per_feed:
            print(f"[feed] channel {key}: {len(matches)} new match(es)")
            entry = {
                "channel_id": feed["channel_id"],
                "matches_total": len(matches),
                "matches": [(g.get("name", "?"), g.get("playing", 0)) for g in matches[:5]],
                "posted": [],
                "errors": [],
            }
            report["feeds"].append(entry)
            chosen = _pick_with_discord(matches, links_by_id)
            entry["with_discord"] = len(chosen)
            sources.append((entry, key, matches))
            print(f"[feed] channel {key}: {len(chosen)} to post")
            selected += [(entry, key, g) for g in chosen]

        if not REQUIRE_DISCORD and len(selected) < MIN_POSTS_PER_SCAN:
            _top_up(selected, sources)

        used = MAX_DISCORD_CHECKS - budget["checks"]
        print(
            f"[feed] discord check: {used} checked, {budget['found']} found, {budget['cached']} cached, "
            f"{budget['known_none']} known none, {budget['limited']} cut short by rate limit, {len(_pending)} waiting"
        )
        report["discord_check"] = (used, budget["found"], budget["limited"], budget["cached"], budget["known_none"], len(_pending))

        if post and selected:
            unique = list({g["id"]: g for _, _, g in selected}.values())
            datas = await build_game_data_batch(session, unique)  # full link lookup, mostly cached by now
            for uid, d in datas.items():
                if d["links"].get("discord"):
                    _remember_discord(uid, d["links"])
            for entry, key, game in selected:
                data = datas.get(game["id"])
                if not data:
                    entry["errors"].append("missing data")
                    continue
                try:
                    await send_game(bot, entry["channel_id"], data)
                except Exception as e:
                    print(f"[feed] failed to post {game.get('id')} to {key}: {e}")
                    entry["errors"].append(str(e)[:80])
                    continue
                entry["posted"].append(game.get("name", "?"))
                posted[key] = (list(posted.get(key, [])) + [game["id"]])[-MAX_REMEMBERED:]
                _save_posted(posted)
                await asyncio.sleep(POST_DELAY)

    _save_discord_cache()
    _save_never()
    report["warnings"] = list(utils.LAST_WARNINGS)
    return report


async def _check_game(session, g: dict, links_by_id: dict, budget: dict):
    """Quick Discord check of one game, cached for 24h. A 429 never counts as 'no Discord':
    the game goes on the retry list and is checked again next scan."""
    uid = g["id"]
    if uid in links_by_id:
        return
    now = time.time()
    hit = _has_discord.get(uid)
    if hit and now - hit[0] < HAS_DISCORD_TTL:
        links_by_id[uid] = hit[1]
        budget["cached"] += 1
        return
    t = _no_discord.get(uid)
    if t and now - t < NO_DISCORD_TTL:
        budget["known_none"] += 1
        return
    if budget["checks"] <= 0 or budget["strikes"] >= STRIKE_LIMIT:
        budget["unchecked"][uid] = g
        return
    budget["checks"] -= 1
    before = utils.RATE_LIMIT_COUNT
    links = await utils._collect_links(session, g, quick=True)
    limited = utils.RATE_LIMIT_COUNT != before
    if links.get("discord"):
        links_by_id[uid] = links
        _remember_discord(uid, links)
        budget["found"] += 1
        budget["strikes"] = 0
    elif limited:
        budget["limited"] += 1
        budget["strikes"] += 1
        budget["unchecked"][uid] = g
        await asyncio.sleep(3)
    else:
        budget["strikes"] = 0
        _remember_none(uid)
    await asyncio.sleep(CHECK_DELAY)


def _interleave(lists: list) -> list:
    """Round-robin over each channel's match list (already highest CCU first), so a busy
    high-CCU channel can't use up the whole check budget before the others get a turn."""
    seen, out = set(), []
    for i in range(max((len(l) for l in lists), default=0)):
        for l in lists:
            if i < len(l) and l[i]["id"] not in seen:
                seen.add(l[i]["id"])
                out.append(l[i])
    return out


async def _merge_pending(session, games: list) -> list:
    """Adds back matches that couldn't be checked last scan (fresh stats, one request per 50)."""
    now = time.time()
    for uid in [u for u, (_, t) in _pending.items() if now - t > PENDING_TTL]:
        _pending.pop(uid, None)
    have = {g["id"] for g in games}
    want = [u for u in _pending if u not in have]
    if want:
        games = games + await fetch_game_details(session, want[:150])
    return games


def _update_pending(candidates: list, budget: dict):
    """Remembers candidates that weren't checked this scan; forgets the ones that were."""
    for g in candidates:
        uid = g["id"]
        if uid in budget["unchecked"]:
            first = _pending[uid][1] if uid in _pending else time.time()
            if uid in _pending or len(_pending) < 300:
                _pending[uid] = (g, first)
        else:
            _pending.pop(uid, None)


def _top_up(selected: list, sources: list):
    """Fewer than MIN_POSTS_PER_SCAN games have a Discord: fill up with games that were
    confirmed to have none (never with games whose Discord status is still unknown)."""
    chosen = {(key, g["id"]) for _, key, g in selected}
    per_channel = {}
    for _, key, _g in selected:
        per_channel[key] = per_channel.get(key, 0) + 1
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
        if per_channel.get(key, 0) >= POSTS_PER_CYCLE:
            continue
        selected.append((entry, key, g))
        per_channel[key] = per_channel.get(key, 0) + 1
        entry["topped_up"] = entry.get("topped_up", 0) + 1


async def _precheck(session, candidates: list, links_by_id: dict, budget: dict):
    """Checks many candidate games at once (CHECK_WORKERS at a time)."""
    sem = asyncio.Semaphore(CHECK_WORKERS)

    async def worker(g):
        async with sem:
            await _check_game(session, g, links_by_id, budget)

    await asyncio.gather(*(worker(g) for g in candidates), return_exceptions=True)


def _pick_with_discord(matches: list, links_by_id: dict) -> list:
    """The first POSTS_PER_CYCLE matches that have a Discord link (game, group or owner)."""
    return [g for g in matches if g["id"] in links_by_id][:POSTS_PER_CYCLE]


def format_report(report: dict) -> str:
    mode = "posted" if report["posted_mode"] else "dry run, nothing posted"
    lines = [f"**Feed scan** ({mode})"]
    charts = ", ".join(f"{v} {ns} sorts → {n}" for v, ns, n in report.get("charts", []))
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
        line = f"#…{str(f['channel_id'])[-4:]}: {f['matches_total']} match(es), {f.get('with_discord', 0)} with Discord"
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
