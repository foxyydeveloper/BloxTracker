"""Auto game feed: every few minutes the bot looks for Roblox games that match a
channel's CCU / visits / age ranges and posts them (same layout as /log, no attachments)."""

import asyncio
import json
import os
import random
import re
import traceback
import uuid
from datetime import datetime, timezone
from urllib.parse import quote

import aiohttp
from discord.ext import tasks

import utils
from utils import (
    GameLogView,
    RateLimited,
    _safe_json,
    fetch_game_data,
    fetch_thumbnails,
)

# ------------------------------------------------------------------ config
# Each feed uses inclusive (min, max) ranges.
FEEDS = [
    {"channel_id": 1573326648265150634, "ccu": (10, 100),    "visits": (0, 100_000),   "days_old": (0, 30)},
    {"channel_id": 1573326685388939274, "ccu": (100, 5000),  "visits": (0, 1_000_000), "days_old": (0, 60)},
    {"channel_id": 1573326748303499294, "ccu": (500, 10000), "visits": (0, 2_500_000), "days_old": (0, 60)},
]

SCAN_INTERVAL_MINUTES = 5   # how often it scans
POSTS_PER_CYCLE = 1         # max new games posted per channel per scan
MAX_SORTS = 12              # how many Roblox discover sorts to read per scan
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
KEYWORDS_PER_CYCLE = 3      # search keywords used per scan (rotates through the list)
SEARCH_DELAY = 3            # seconds between searches (Roblox rate limits them quickly)
DETAILS_CHUNK = 50          # Roblox rejects more than 50 universe IDs per request
MAX_REMEMBERED = 2000       # posted games remembered per channel
# Used even if Roblox's list of sorts can't be read
FALLBACK_SORTS = ["top-trending", "up-and-coming", "top-playing-now", "top-revisited", "fun-with-friends"]

POSTED_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "posted_games.json")
_keyword_cursor = 0
_lock = None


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


async def discover_universe_ids(session, report: dict = None) -> list:
    """Universe IDs from Roblox's discover sorts plus a few rotating keyword searches."""
    global _keyword_cursor
    report = report if report is not None else {}
    report.setdefault("sorts", [])
    report.setdefault("searches", [])
    sid = str(uuid.uuid4())
    base = "https://apis.roblox.com"
    found = []

    sorts = await _safe_json(
        session, f"{base}/explore-api/v1/get-sorts?sessionId={sid}&device=computer&country=all", "explore-sorts"
    )
    sort_ids = list(dict.fromkeys(_game_sort_ids(sorts) + FALLBACK_SORTS))[:MAX_SORTS]
    for sort_id in sort_ids:
        content = await _safe_json(
            session,
            f"{base}/explore-api/v1/get-sort-content?sessionId={sid}&sortId={quote(sort_id)}&device=computer&country=all",
            f"sort:{sort_id}",
        )
        values = _walk_values(content, "universeId")
        report["sorts"].append((sort_id, len(values)))
        found += values
        await asyncio.sleep(0.4)

    for _ in range(min(KEYWORDS_PER_CYCLE, len(SEARCH_KEYWORDS))):
        kw = SEARCH_KEYWORDS[_keyword_cursor % len(SEARCH_KEYWORDS)]
        _keyword_cursor += 1
        url = f"{base}/search-api/omni-search?searchQuery={quote(kw)}&sessionId={sid}&pageType=all"
        try:
            result = await utils._request(session, url)
        except RateLimited as e:
            utils._warn(f"[search:{kw}] {e}")
            report["searches"].append((kw, "rate limited"))
            break  # skip the remaining searches this scan
        except Exception as e:
            utils._warn(f"[search:{kw}] failed: {e}")
            report["searches"].append((kw, "failed"))
            continue
        values = _walk_values(result, "universeId")
        report["searches"].append((kw, len(values)))
        found += values
        await asyncio.sleep(SEARCH_DELAY)

    ids = []
    for v in found:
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
    """Live CCU / visits / created date for many games (50 per request)."""
    games = []
    budget = {"left": 40}
    for i in range(0, len(ids), DETAILS_CHUNK):
        games += await _details_batch(session, ids[i : i + DETAILS_CHUNK], budget)
        await asyncio.sleep(0.3)
    return games


# --------------------------------------------------------------- filtering

def _age_days(created: str, now: datetime) -> float:
    dt = datetime.fromisoformat(re.sub(r"\.\d+", "", created).replace("Z", "+00:00"))
    return (now - dt).total_seconds() / 86400


def _in_range(value, rng) -> bool:
    return rng[0] <= value <= rng[1]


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
        if (
            _in_range(g.get("playing", 0), feed["ccu"])
            and _in_range(g.get("visits", 0), feed["visits"])
            and _in_range(age, feed["days_old"])
        ):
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

async def post_game(bot, channel_id: int, game: dict):
    channel = bot.get_channel(channel_id) or await bot.fetch_channel(channel_id)
    data = await fetch_game_data(f"https://www.roblox.com/games/{game['rootPlaceId']}", with_links=True)
    thumbs = await fetch_thumbnails(data["universe_id"])
    await channel.send(view=GameLogView(data, [], image_urls=thumbs))


async def run_cycle(bot, post: bool = True) -> dict:
    """One scan. With post=False nothing is posted or remembered (dry run). Returns a report."""
    global _lock
    if _lock is None:
        _lock = asyncio.Lock()
    async with _lock:  # a manual /feedscan never overlaps the timed scan
        return await _run_cycle(bot, post)


async def _run_cycle(bot, post: bool) -> dict:
    report = {"posted_mode": post, "sorts": [], "searches": [], "found": 0, "details": 0, "feeds": []}
    utils.LAST_WARNINGS.clear()

    posted = _load_posted()
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
        ids = await discover_universe_ids(session, report)
        games = await fetch_game_details(session, ids)
    report["found"], report["details"] = len(ids), len(games)
    print(f"[feed] found {len(ids)} games, {len(games)} with details")

    now = datetime.now(timezone.utc)
    stop = False
    for feed in FEEDS:
        key = str(feed["channel_id"])
        seen = {str(x) for x in posted.get(key, [])}
        matches = pick_games(games, feed, seen, now)
        print(f"[feed] channel {key}: {len(matches)} new match(es)")
        entry = {
            "channel_id": feed["channel_id"],
            "matches_total": len(matches),
            "matches": [(g.get("name", "?"), g.get("playing", 0)) for g in matches[:5]],
            "posted": [],
            "errors": [],
        }
        report["feeds"].append(entry)
        if not post or stop:
            continue

        for game in matches[:POSTS_PER_CYCLE]:
            try:
                await post_game(bot, feed["channel_id"], game)
            except RateLimited as e:
                print(f"[feed] {e} Pausing until the next scan.")
                entry["errors"].append("rate limited, paused")
                stop = True
                break
            except Exception as e:
                print(f"[feed] failed to post {game.get('id')} to {key}: {e}")
                entry["errors"].append(str(e)[:80])
                continue
            entry["posted"].append(game.get("name", "?"))
            posted[key] = (list(posted.get(key, [])) + [game["id"]])[-MAX_REMEMBERED:]
            _save_posted(posted)
            await asyncio.sleep(1)

    report["warnings"] = list(utils.LAST_WARNINGS)
    return report


def format_report(report: dict) -> str:
    mode = "posted" if report["posted_mode"] else "dry run, nothing posted"
    lines = [f"**Feed scan** ({mode})"]
    lines.append("Sorts: " + (", ".join(f"{s} {n}" for s, n in report["sorts"]) or "none"))
    if report["searches"]:
        lines.append("Searches: " + ", ".join(f"{k} {n}" for k, n in report["searches"]))
    lines.append(f"Games found: {report['found']} (details for {report['details']})")
    for f in report["feeds"]:
        line = f"#…{str(f['channel_id'])[-4:]}: {f['matches_total']} match(es)"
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
    @tasks.loop(minutes=SCAN_INTERVAL_MINUTES)
    async def feed_loop():
        try:
            await run_cycle(bot)
        except Exception:
            traceback.print_exc()

    @feed_loop.before_loop
    async def _wait_ready():
        await bot.wait_until_ready()

    feed_loop.start()
