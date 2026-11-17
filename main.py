"""
Roblox Experience Finder - discord.py bot

Slash command:
    /findgames [count] [min_ccu] [max_ccu] [min_visits] [max_visits] [keyword] [require_discord]

Defaults: 400-5,000 CCU, 100k-5M visits, 5 results, only games with a Discord link.

Environment variable required:
    DISCORD_TOKEN   -> your bot token (set it in the bot-hosting.net panel, never commit it to GitHub)

requirements.txt:
    discord.py
    aiohttp
"""

import asyncio
import logging
import os
import random
import time
import uuid

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

# ----------------------------- CONFIG ---------------------------------------

TOKEN = os.getenv("DISCORD_TOKEN")

DEFAULT_MIN_CCU = 400
DEFAULT_MAX_CCU = 5_000
DEFAULT_MIN_VISITS = 100_000
DEFAULT_MAX_VISITS = 5_000_000

PAGES_PER_SORT = 10       # how deep to page through each Roblox discovery sort
MAX_SORTS = 40            # how many discovery sorts to scan

# Used when no keyword is given, to pull in mid-sized games that never hit the top lists
DISCOVERY_KEYWORDS = [
    "tycoon", "simulator", "obby", "rpg", "anime", "horror", "survival", "fighting",
    "shooter", "racing", "story", "roleplay", "tower defense", "sandbox", "clicker",
    "adventure", "battlegrounds", "pvp", "co-op", "puzzle", "sports", "farming",
    "fishing", "pet", "dungeon", "zombie", "escape", "parkour", "hangout", "strategy",
]
DETAILS_CHUNK = 50        # universe IDs per details request
SOCIAL_CONCURRENCY = 8    # parallel social-link lookups
CACHE_SECONDS = 180       # reuse scan results for a few minutes (be nice to Roblox)

EXPLORE_API = "https://apis.roblox.com/explore-api/v1"
SEARCH_API = "https://apis.roblox.com/search-api/omni-search"
GAMES_API = "https://games.roblox.com/v1/games"

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("roblox-finder")

# ----------------------------- ROBLOX CLIENT --------------------------------


class RobloxClient:
    def __init__(self, session: aiohttp.ClientSession):
        self.session = session
        self.session_id = str(uuid.uuid4())
        self._cache: dict[str, tuple[float, set[int]]] = {}

    async def _get_json(self, url: str, params: dict | None = None, retries: int = 3):
        for attempt in range(retries):
            try:
                async with self.session.get(
                    url, params=params, timeout=aiohttp.ClientTimeout(total=15)
                ) as resp:
                    if resp.status == 429:
                        await asyncio.sleep(1.5 * (attempt + 1))
                        continue
                    if resp.status != 200:
                        log.warning("GET %s -> %s", url, resp.status)
                        return None
                    return await resp.json()
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                log.warning("Request error on %s: %s", url, e)
                await asyncio.sleep(1)
        return None

    # ---- discovery: collect candidate universe IDs ----

    async def _discover_from_sorts(self) -> set[int]:
        base = {"sessionId": self.session_id, "device": "computer", "country": "all"}
        data = await self._get_json(f"{EXPLORE_API}/get-sorts", base)
        if not data:
            return set()

        sorts = [
            s for s in data.get("sorts", [])
            if s.get("sortId") and s.get("contentType", "Games") == "Games"
        ][:MAX_SORTS]

        async def scan_sort(sort_id: str) -> set[int]:
            ids: set[int] = set()
            token = None
            for _ in range(PAGES_PER_SORT):
                params = {**base, "sortId": sort_id}
                if token:
                    params["pageToken"] = token
                page = await self._get_json(f"{EXPLORE_API}/get-sort-content", params)
                if not page:
                    break
                for g in page.get("games", []):
                    if g.get("universeId"):
                        ids.add(int(g["universeId"]))
                token = page.get("nextPageToken")
                if not token:
                    break
            return ids

        results = await asyncio.gather(*(scan_sort(s["sortId"]) for s in sorts))
        return set().union(*results) if results else set()

    async def _discover_from_keyword(self, keyword: str) -> set[int]:
        ids: set[int] = set()
        params = {"searchQuery": keyword, "sessionId": self.session_id, "pageType": "all"}
        data = await self._get_json(SEARCH_API, params)
        if not data:
            return ids
        for group in data.get("searchResults", []):
            if group.get("contentGroupType") != "Game":
                continue
            for item in group.get("contents", []):
                if item.get("universeId"):
                    ids.add(int(item["universeId"]))
        return ids

    async def discover(self, keyword: str | None) -> set[int]:
        key = (keyword or "").strip().lower()
        cached = self._cache.get(key)
        if cached and time.time() - cached[0] < CACHE_SECONDS:
            return cached[1]

        if key:
            ids = await self._discover_from_keyword(key)
        else:
            sem = asyncio.Semaphore(5)

            async def kw(k: str) -> set[int]:
                async with sem:
                    return await self._discover_from_keyword(k)

            parts = await asyncio.gather(
                self._discover_from_sorts(), *(kw(k) for k in DISCOVERY_KEYWORDS)
            )
            ids = set().union(*parts)

        self._cache[key] = (time.time(), ids)
        return ids

    # ---- details + socials ----

    async def get_details(self, universe_ids: list[int]) -> list[dict]:
        chunks = [
            universe_ids[i:i + DETAILS_CHUNK]
            for i in range(0, len(universe_ids), DETAILS_CHUNK)
        ]

        async def fetch(chunk: list[int]) -> list[dict]:
            data = await self._get_json(
                GAMES_API, {"universeIds": ",".join(map(str, chunk))}
            )
            return data.get("data", []) if data else []

        out: list[dict] = []
        for batch in await asyncio.gather(*(fetch(c) for c in chunks)):
            out.extend(batch)
        return out

    async def get_discord(self, universe_id: int) -> str | None:
        data = await self._get_json(f"{GAMES_API}/{universe_id}/social-links/list")
        if not data:
            return None
        for link in data.get("data", []):
            url = (link.get("url") or "").strip()
            if str(link.get("type", "")).lower() == "discord" or "discord" in url.lower():
                return url
        return None


# ----------------------------- BOT ------------------------------------------


class FinderBot(commands.Bot):
    def __init__(self):
        super().__init__(command_prefix="!", intents=discord.Intents.default())
        self.http_session: aiohttp.ClientSession | None = None
        self.roblox: RobloxClient | None = None

    async def setup_hook(self):
        self.http_session = aiohttp.ClientSession(
            headers={"User-Agent": "RobloxExperienceFinderBot/1.0"}
        )
        self.roblox = RobloxClient(self.http_session)
        await self.tree.sync()
        log.info("Slash commands synced.")

    async def close(self):
        if self.http_session:
            await self.http_session.close()
        await super().close()


bot = FinderBot()


@bot.event
async def on_ready():
    log.info("Logged in as %s (%s)", bot.user, bot.user.id)


def fmt(n: int) -> str:
    return f"{n:,}"


@bot.tree.command(
    name="findgames",
    description="Find Roblox experiences within a CCU and visits range.",
)
@app_commands.describe(
    count="How many games to show (1-10)",
    min_ccu="Minimum concurrent players",
    max_ccu="Maximum concurrent players",
    min_visits="Minimum total visits",
    max_visits="Maximum total visits",
    keyword="Optional search keyword (e.g. 'tycoon') instead of browsing top lists",
    require_discord="Only show games that list a Discord server",
)
async def findgames(
    interaction: discord.Interaction,
    count: app_commands.Range[int, 1, 10] = 5,
    min_ccu: app_commands.Range[int, 0, 1_000_000] = DEFAULT_MIN_CCU,
    max_ccu: app_commands.Range[int, 0, 1_000_000] = DEFAULT_MAX_CCU,
    min_visits: app_commands.Range[int, 0, 100_000_000_000] = DEFAULT_MIN_VISITS,
    max_visits: app_commands.Range[int, 0, 100_000_000_000] = DEFAULT_MAX_VISITS,
    keyword: str | None = None,
    require_discord: bool = True,
):
    await interaction.response.defer(thinking=True)

    if min_ccu > max_ccu or min_visits > max_visits:
        await interaction.followup.send("Your minimum values can't be higher than your maximums.")
        return

    roblox = bot.roblox
    universe_ids = list(await roblox.discover(keyword))
    if not universe_ids:
        await interaction.followup.send(
            "Couldn't pull any games from Roblox right now. Try again in a minute."
        )
        return

    details = await roblox.get_details(universe_ids)
    matches = [
        g for g in details
        if min_ccu <= g.get("playing", 0) <= max_ccu
        and min_visits <= g.get("visits", 0) <= max_visits
        and g.get("rootPlaceId")
    ]
    random.shuffle(matches)

    # Look up Discord links until we have enough results
    sem = asyncio.Semaphore(SOCIAL_CONCURRENCY)

    async def with_discord(game: dict) -> tuple[dict, str | None]:
        async with sem:
            return game, await roblox.get_discord(game["id"])

    results: list[tuple[dict, str | None]] = []
    batch_size = max(count * 3, 10)
    for i in range(0, len(matches), batch_size):
        batch = await asyncio.gather(*(with_discord(g) for g in matches[i:i + batch_size]))
        for game, invite in batch:
            if invite or not require_discord:
                results.append((game, invite))
        if len(results) >= count:
            break

    results = results[:count]

    if not results:
        if matches and require_discord:
            reason = (
                f"{len(matches)} were in your CCU/visits range, but none list a Discord. "
                "Try running it again, or set require_discord to False."
            )
        elif not matches:
            reason = "None were in your CCU/visits range. Try widening the ranges or using a keyword."
        else:
            reason = "Try running it again."
        await interaction.followup.send(f"Scanned {len(details)} games. {reason}")
        return

    embed = discord.Embed(
        title="Roblox Experiences Found",
        description=(
            f"{fmt(min_ccu)}-{fmt(max_ccu)} CCU | "
            f"{fmt(min_visits)}-{fmt(max_visits)} visits"
            + (f" | keyword: {keyword}" if keyword else "")
        ),
        color=discord.Color.blurple(),
    )
    for game, invite in results:
        link = f"https://www.roblox.com/games/{game['rootPlaceId']}"
        embed.add_field(
            name=game.get("name", "Unknown")[:256],
            value=(
                f"**Link:** [Play on Roblox]({link})\n"
                f"**Discord:** {invite or 'None listed'}\n"
                f"**CCU:** {fmt(game.get('playing', 0))} | "
                f"**Visits:** {fmt(game.get('visits', 0))}"
            ),
            inline=False,
        )
    embed.set_footer(text=f"Scanned {len(details)} games | Data from Roblox public APIs")

    await interaction.followup.send(embed=embed)


if __name__ == "__main__":
    if not TOKEN:
        raise SystemExit("DISCORD_TOKEN environment variable is not set.")
    bot.run(TOKEN)
