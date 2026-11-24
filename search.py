"""/search: finds Roblox games on demand that fit a CCU / visits / age range (and optional keywords).

    /search limit:5 ccu:1000-1500 visits:0-1500000 days_old:0-60 keywords:+1 ragdoll

Where the games come from:
  * the games the feed saw in its last scans (instant, see feed.recent_games), and
  * a short live discovery of its own (chart sorts + keyword searches, SEARCH_SECONDS long).
The best matches (highest CCU first) are re-checked live right before they are shown, so the
numbers on the cards are current. Results are posted as the same game cards the feed uses, only
visible to the person who ran the command (unless ephemeral is set to False).
"""

import asyncio
import re
import time
import uuid
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import quote

import discord
from discord import app_commands

import feed
import utils
from submissions import scouts_only
from utils import GameView, GameStatsError, build_game_data_batch, safe_json

# ------------------------------------------------------------------ config

MAX_LIMIT = 10  # most games one command can return
SEARCH_SECONDS = 15  # how long the live discovery runs
EXPLORE_WORKERS = 3  # chart sorts read at the same time
SEARCH_WORKERS = 2  # keyword searches running at the same time
MAX_KEYWORDS = 5  # keywords used per command (more would only slow the search down)
COOLDOWN_SECONDS = 30  # per user
REQUIRE_DISCORD = False  # True = only show games with a Discord link on the game or its group (like the feed)
SEND_DELAY = 0.3  # seconds between cards

BLANK_WORDS = {"null", "none"}  # typed into an optional input, they mean "leave it blank"

_lock: Optional[asyncio.Lock] = None  # one live search at a time, so /search can't flood Roblox

# ------------------------------------------------------------------ parsing

_NUM = r"(\d[\d,_]*(?:\.\d+)?)\s*([kKmM]?)"
_RANGE_RE = re.compile(rf"^\s*{_NUM}\s*(?:-|–|—|to)\s*{_NUM}\s*$")
_MULT = {"": 1, "k": 1_000, "m": 1_000_000}


class InputError(Exception):
    pass


def _number(digits: str, suffix: str) -> float:
    value = float(digits.replace(",", "").replace("_", "")) * _MULT[suffix.lower()]
    return int(value) if value == int(value) else value


def parse_range(text: str, name: str, example: str) -> tuple:
    """'1000-1500' -> (1000, 1500). Also accepts '1,000 - 1,500', '1k-1.5m' and '10 to 20'."""
    m = _RANGE_RE.match(text or "")
    if not m:
        raise InputError(f"**{name}** must look like a range, for example `{example}`.")
    low, high = _number(m[1], m[2]), _number(m[3], m[4])
    if low > high:
        raise InputError(f"**{name}**: the first number can't be bigger than the second (you wrote `{text.strip()}`).")
    return low, high


def is_blank(text: Optional[str]) -> bool:
    """True for an empty input or when the user typed null / none (= leave this input out)."""
    return not text or not text.strip() or text.strip().casefold() in BLANK_WORDS


def parse_keywords(text: Optional[str]) -> tuple:
    """'+1 Ragdoll' -> ('+1', 'ragdoll'). Separated by spaces (commas are ignored), capitals never matter."""
    if is_blank(text):
        return ()
    words = [w for w in re.split(r"[\s,]+", text.casefold()) if w]
    words = tuple(dict.fromkeys(words))
    if len(words) > MAX_KEYWORDS:
        raise InputError(f"Use at most {MAX_KEYWORDS} keywords (you gave {len(words)}).")
    return words


def _fmt_range(rng: tuple) -> str:
    return f"{rng[0]:,}–{rng[1]:,}"


# ------------------------------------------------------------------ discovery


async def _keyword_worker(deadline: float, session_id: str, found: list, report: dict, keywords: tuple):
    """Searches the user's own keywords one after another (until the time is up)."""
    for kw in keywords:
        if time.monotonic() >= deadline or utils.gate_penalty("search") >= feed.MAX_PAUSE:
            return
        url = f"{feed.SEARCH_URL}?searchQuery={quote(kw)}&sessionId={session_id}&pageType=all"
        result = await safe_json(url, f"search:{kw}", feed._discovery_headers(), retries=1)
        if result is None:
            report["searches_failed"] += 1
            continue
        ids = feed._universe_ids(result)
        found.extend(ids)
        report["searches"] += 1
        report["search_games"] += len(ids)


async def _discover(keywords: tuple) -> tuple:
    """Universe ids from chart sorts and searches, read side by side for SEARCH_SECONDS."""
    report = {"charts": {}, "sorts_failed": 0, "searches": 0, "searches_failed": 0, "search_games": 0}
    deadline = time.monotonic() + SEARCH_SECONDS
    session_id = str(uuid.uuid4())
    found = []
    tasks = [
        asyncio.ensure_future(feed._explore_worker(deadline, session_id, found, report))
        for _ in range(EXPLORE_WORKERS)
    ]
    if keywords:
        # the user's keywords first (a name search is the best way to find them), then general searches
        tasks.append(asyncio.ensure_future(_keyword_worker(deadline, session_id, found, report, keywords)))
        tasks += [
            asyncio.ensure_future(feed._search_worker(deadline, session_id, found, report))
            for _ in range(SEARCH_WORKERS - 1)
        ]
    else:
        tasks += [
            asyncio.ensure_future(feed._search_worker(deadline, session_id, found, report))
            for _ in range(SEARCH_WORKERS)
        ]
    _done, pending = await asyncio.wait(tasks, timeout=SEARCH_SECONDS + 10)
    for t in pending:
        t.cancel()
    for r in await asyncio.gather(*tasks, return_exceptions=True):
        if isinstance(r, Exception) and not isinstance(r, asyncio.CancelledError):
            utils.warn(f"[search] worker crashed: {r!r}")
    ids = []
    for v in found:
        try:
            ids.append(int(v))
        except (TypeError, ValueError):
            pass
    return list(dict.fromkeys(ids)), report


# ------------------------------------------------------------------ filtering


def _in_range(value, rng) -> bool:
    return rng[0] <= value <= rng[1]


def _fits(game: dict, age: float, ccu, visits, days, keywords) -> bool:
    if not _in_range(game.get("playing", 0), ccu) or not _in_range(game.get("visits", 0), visits):
        return False
    if days is not None and not _in_range(age, days):
        return False
    if keywords:
        name = (game.get("name") or "").casefold()
        if not any(k in name for k in keywords):
            return False
    return True


def _matches(games: dict, ccu, visits, days, keywords) -> list:
    """Games (by universe id) that fit every filter, highest CCU first."""
    now = datetime.now(timezone.utc)
    out = [g for g, age in feed._with_ages(list(games.values()), now) if _fits(g, age, ccu, visits, days, keywords)]
    out.sort(key=lambda g: g.get("playing", 0), reverse=True)
    return out


async def find_games(limit: int, ccu, visits, days, keywords) -> tuple:
    """Returns (games to show, info dict)."""
    pool = {g["id"]: g for g in feed.recent_games() if g.get("id") is not None}
    pool_size = len(pool)

    ids, report = await _discover(keywords)
    live = {g["id"]: g for g in await feed.fetch_game_details(ids) if g.get("id") is not None}
    games = {**pool, **live}  # a live reading wins over an older one

    matches = _matches(games, ccu, visits, days, keywords)

    # Re-check the best candidates live: pool entries can be a few minutes old, CCU moves.
    top = matches[: limit * 3]
    stale = [g["id"] for g in top if g["id"] not in live]
    if stale:
        for g in await feed.fetch_game_details(stale):
            if g.get("id") is not None:
                games[g["id"]] = g
        matches = _matches(games, ccu, visits, days, keywords)

    selected = matches
    if REQUIRE_DISCORD:
        selected = await _only_with_discord(matches, limit)
    info = {
        "scanned": len(games),
        "from_feed": pool_size,
        "live_found": len(ids),
        "matches": len(matches),
        "searches": report["searches"],
    }
    return selected[:limit], info


async def _only_with_discord(matches: list, limit: int) -> list:
    """Keeps matches that have a Discord link on the game or its group (cached checks, same as the feed)."""
    budget = feed._Budget(deadline=time.monotonic() + feed.CHECK_SECONDS)
    links_by_id = {}
    await feed._precheck(matches[: limit * 4], links_by_id, budget)
    await feed._save_discord_cache()
    return [g for g in matches if g["id"] in links_by_id]


# ------------------------------------------------------------------ command


def _summary(shown: int, ccu, visits, days, keywords) -> str:
    parts = [f"CCU {_fmt_range(ccu)}", f"visits {_fmt_range(visits)}"]
    if days is not None:
        parts.append(f"age {_fmt_range(days)} days")
    if keywords:
        parts.append("keywords: " + ", ".join(f"`{k}`" for k in keywords))
    return f"🔎 **{shown} game{'s' if shown != 1 else ''}** · " + " · ".join(parts)


@app_commands.command(name="search", description="Find Roblox games by CCU, visits and age")
@app_commands.describe(
    limit=f"How many games to show (max {MAX_LIMIT})",
    ccu="Players right now, as a range. Example: 1000-1500",
    visits="Total visits, as a range. Example: 0-1500000",
    days_old="(Optional) Game age in days, as a range. Example: 0-60 (type null to leave blank)",
    keywords="(Optional) Words in the game name, separated by a space. Example: +1 ragdoll (type null to leave blank)",
    ephemeral="Only you can see the results (default: yes). Set to False to post them for everyone",
)
@app_commands.checks.cooldown(1, COOLDOWN_SECONDS)
@scouts_only()
async def search_command(
    interaction: discord.Interaction,
    limit: app_commands.Range[int, 1, MAX_LIMIT],
    ccu: str,
    visits: str,
    days_old: Optional[str] = None,
    keywords: Optional[str] = None,
    ephemeral: bool = True,
):
    # Validate before doing any work, so a typo is answered instantly
    try:
        ccu_rng = parse_range(ccu, "CCU", "1000-1500")
        visits_rng = parse_range(visits, "Visits", "0-1500000")
        days_rng = None if is_blank(days_old) else parse_range(days_old, "Days old", "0-60")
        words = parse_keywords(keywords)
    except InputError as e:
        await interaction.response.send_message(str(e), ephemeral=True)
        return

    await interaction.response.defer(ephemeral=ephemeral)  # the search takes longer than Discord's 3 seconds

    global _lock
    if _lock is None:
        _lock = asyncio.Lock()
    waiting = _lock.locked()
    if waiting:
        await interaction.edit_original_response(content="⏳ Another search is running, yours is next...")
    async with _lock:
        try:
            games, info = await find_games(limit, ccu_rng, visits_rng, days_rng, words)
            datas = await build_game_data_batch(games, owner_links=False) if games else {}
        except GameStatsError as e:
            await interaction.edit_original_response(content=str(e))
            return

    if not games:
        await interaction.edit_original_response(
            content=(
                f"No games found for those filters.\n{_summary(0, ccu_rng, visits_rng, days_rng, words)}\n"
                f"I looked at {info['scanned']:,} games. Try a wider CCU / visits range or fewer keywords."
            )
        )
        return

    shown = [datas[g["id"]] for g in games if g["id"] in datas]
    await interaction.edit_original_response(content=_summary(len(shown), ccu_rng, visits_rng, days_rng, words))
    for data in shown:
        try:
            await interaction.followup.send(view=GameView(data), ephemeral=ephemeral)
        except discord.HTTPException as e:
            print(f"[search] couldn't send {data['universe_id']}: HTTP {e.status} {e.text}")
        await asyncio.sleep(SEND_DELAY)


def register_search_command(bot):
    bot.tree.add_command(search_command)
