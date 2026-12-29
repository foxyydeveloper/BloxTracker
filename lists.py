"""/top and /games: ranked lists of the games the bot tracks. Different from /search: /search hunts Roblox live,
these read the CCU history already saved every 15 minutes, so they answer instantly and can rank by growth.

    /top     the games doing best: biggest CCU growth over the last day (1d) or week (7d)
    /games   any list: filters on CCU / visits / age / keywords, sorted by CCU, growth, visits or newest

Results are shown as numbered pages in an embed (10 per page) with Prev / Next buttons:
    1. [Game name](game link) · [Discord](discord link)
       👥 1,234 CCU · 👁 56,789 visits · 1d ▲12.3% · 7d ▼4.5%
By default only games that have a Discord on the game or its group are listed (cached answers are free, the rest
are checked live in order until the list is full).
"""

import time
from typing import Optional

import discord
from discord import app_commands

import database as db
import feeds
from feeds import InputError, fmt_growth, is_blank, parse_keywords, parse_range, scouts_only

PAGE_SIZE = 10  # games per page
MAX_LIST = 100  # most games one list can hold
DEFAULT_LIMIT = 20
CANDIDATES_PER_GAME = 8  # candidates read from the database per wanted game (many have no Discord)
MAX_CANDIDATES = 1500
RESOLVE_CHUNK = 60  # candidates Discord-checked per round
RESOLVE_SECONDS = 40  # time limit for the Discord checking
MIN_BASE = 20  # growth only counts when the CCU a day / a week ago was at least this (3 -> 30 CCU is noise)
TOP_MIN_CCU = 50  # /top ignores games below this CCU unless told otherwise
VIEW_TIMEOUT = 600

SORT_LABELS = {
    "ccu": "highest CCU", "growth_1d": "1d growth", "growth_7d": "7d growth", "visits": "most visits", "newest": "newest",
}
SORT_CHOICES = [
    app_commands.Choice(name="Highest CCU", value="ccu"),
    app_commands.Choice(name="1d growth", value="growth_1d"),
    app_commands.Choice(name="7d growth", value="growth_7d"),
    app_commands.Choice(name="Most visits", value="visits"),
    app_commands.Choice(name="Newest", value="newest"),
]
PERIOD_CHOICES = [app_commands.Choice(name="Past day", value="growth_1d"), app_commands.Choice(name="Past week", value="growth_7d")]


# ------------------------------------------------------------------ building a list


def _plain(text: str, limit: int = 60) -> str:
    """A game name that is safe inside [text](link)."""
    text = (text or "Unknown").replace("[", "(").replace("]", ")").replace("\n", " ").strip()
    return discord.utils.escape_markdown(text[:limit] + ("…" if len(text) > limit else ""))


async def _resolve_discord(rows: list, limit: int) -> tuple:
    """Walks `rows` in rank order and keeps the games that have a Discord on the game or its group, until `limit`.
    Answers already cached cost nothing; the others are read from Roblox and checked in rounds."""
    links_by_id: dict = {}
    kept: list = []
    budget = feeds._Budget(checks=feeds.MAX_DISCORD_CHECKS * 2, deadline=time.monotonic() + RESOLVE_SECONDS)
    pos = 0
    while pos < len(rows) and len(kept) < limit:
        chunk = rows[pos : pos + RESOLVE_CHUNK]
        pos += RESOLVE_CHUNK
        unknown = [r["uid"] for r in chunk if not db.discord_hit(r["uid"]) and not db.discord_none(r["uid"])]
        details: dict = {}
        if unknown and not budget.spent:
            details = {g["id"]: g for g in await feeds.fetch_game_details(unknown, budget=len(unknown) // feeds.DETAILS_CHUNK + 2)}
        # a game that is not cached needs its Roblox record to be checked; without it, it is simply skipped
        games = [details[r["uid"]] if r["uid"] in details else {"id": r["uid"]} for r in chunk
                 if r["uid"] in details or db.discord_hit(r["uid"]) or db.discord_none(r["uid"])]
        await feeds._precheck(games, links_by_id, budget)
        for r in chunk:
            if r["uid"] in links_by_id:
                kept.append(r)
                if len(kept) >= limit:
                    break
    return kept, links_by_id


async def build_list(params: dict) -> tuple:
    """-> (items, info). items are the rows of db.ranked_games plus 'discord' (a url, or None).
    params: limit, ccu / visits / days_old = (min, max) or None, keywords, sort, min_growth, min_ccu, need_discord."""
    limit = max(1, min(int(params.get("limit") or DEFAULT_LIMIT), MAX_LIST))
    need = params.get("need_discord", True)
    ccu = params.get("ccu")
    if params.get("min_ccu"):
        lo, hi = ccu or (0, 10**9)
        ccu = (max(lo, params["min_ccu"]), hi)
    rows = await db.ranked_games(
        ccu=ccu, visits=params.get("visits"), days=params.get("days_old"), keywords=tuple(params.get("keywords") or ()),
        sort=params.get("sort") or "ccu", min_growth=params.get("min_growth"), min_base=MIN_BASE,
        limit=min(MAX_CANDIDATES, limit * CANDIDATES_PER_GAME) if need else limit,
    )
    info = {"candidates": len(rows)}
    if not need:
        items = [dict(r, discord=None) for r in rows[:limit]]
        for it in items:
            hit = db.discord_hit(it["uid"])
            it["discord"] = hit["discord"][0][0] if hit and hit.get("discord") else None
        return items, info
    kept, links_by_id = await _resolve_discord(rows, limit)
    items = [dict(r, discord=(links_by_id[r["uid"]].get("discord") or [(None, None)])[0][0]) for r in kept]
    return items, info


# ------------------------------------------------------------------ showing it


def _count(n) -> str:
    return "?" if n is None else f"{n:,}"


def format_item(rank: int, it: dict) -> str:
    title = f"[{_plain(it['name'])}](https://www.roblox.com/games/{it['place_id']})"
    if it.get("discord"):
        title += f" · [Discord]({it['discord']})"
    stats = f"👥 {_count(it['ccu'])} CCU · 👁 {_count(it.get('visits'))} visits · 1d {fmt_growth(it.get('g1'))} · 7d {fmt_growth(it.get('g7'))}"
    return f"**{rank}.** {title}\n{stats}"


def describe(params: dict) -> str:
    bits = [f"sorted by {SORT_LABELS.get(params.get('sort') or 'ccu', 'highest CCU')}"]
    for key, label in (("ccu", "CCU"), ("visits", "visits"), ("days_old", "age (days)")):
        if params.get(key):
            bits.append(f"{label} {params[key][0]:,}–{params[key][1]:,}")
    if params.get("min_ccu"):
        bits.append(f"CCU ≥ {params['min_ccu']:,}")
    if params.get("keywords"):
        bits.append("keywords: " + ", ".join(params["keywords"]))
    if params.get("min_growth") is not None:
        bits.append(f"growth ≥ {params['min_growth']:g}%")
    return " · ".join(bits)


class ListView(discord.ui.View):
    """Numbered pages with Prev / Next buttons. Anyone can turn the pages; the buttons stop working after 10 minutes."""

    def __init__(self, items: list, title: str, footer: str):
        super().__init__(timeout=VIEW_TIMEOUT)
        self.items, self.title, self.footer, self.page = items, title, footer, 0
        self.pages = max(1, -(-len(items) // PAGE_SIZE))
        self.message: Optional[discord.Message] = None
        self._sync()

    def embed(self) -> discord.Embed:
        start = self.page * PAGE_SIZE
        chunk = self.items[start : start + PAGE_SIZE]
        text = "\n\n".join(format_item(start + i + 1, it) for i, it in enumerate(chunk))[:4000]
        e = discord.Embed(title=self.title, description=text or "Nothing here.", colour=discord.Colour(0x5865F2))
        e.set_footer(text=f"Page {self.page + 1}/{self.pages} · games {start + 1}–{start + len(chunk)} of {len(self.items)} · {self.footer}"[:2048])
        return e

    def _sync(self):
        self.prev_button.disabled = self.page <= 0
        self.next_button.disabled = self.page >= self.pages - 1

    async def _turn(self, interaction: discord.Interaction, step: int):
        self.page = max(0, min(self.pages - 1, self.page + step))
        self._sync()
        await interaction.response.edit_message(embed=self.embed(), view=self)

    @discord.ui.button(label="◀ Prev", style=discord.ButtonStyle.secondary)
    async def prev_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._turn(interaction, -1)

    @discord.ui.button(label="Next ▶", style=discord.ButtonStyle.primary)
    async def next_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._turn(interaction, 1)

    async def on_timeout(self):
        for child in self.children:
            child.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass


async def respond(interaction, params: dict, title: str = "🔎 Games", ephemeral: bool = True):
    """Builds the list and sends it. `interaction` needs response.defer / followup.send. Already deferred callers pass ephemeral as they like."""
    items, info = await build_list(params)
    patience = feeds._PATIENCE.get()
    if not items and info["candidates"] and patience and patience.told:
        return await interaction.followup.send(feeds.BUSY, ephemeral=True)
    if not items:
        return await interaction.followup.send(
            f"No tracked games match that.\n-# {describe(params)}\nTry a wider range, fewer keywords, or allow games without a Discord. "
            f"({info['candidates']:,} candidate(s) before the Discord check.)",
            ephemeral=True,
        )
    view = ListView(items, title, describe(params) + ("" if params.get("need_discord", True) else " · Discord not required"))
    view.message = await interaction.followup.send(embed=view.embed(), view=view if view.pages > 1 else discord.utils.MISSING, ephemeral=ephemeral)
    return view.message


# ------------------------------------------------------------------ commands


def _parse_common(ccu, visits, days_old, keywords) -> dict:
    out: dict = {}
    if not is_blank(ccu):
        out["ccu"] = parse_range(ccu, "CCU", "100-2000")
    if not is_blank(visits):
        out["visits"] = parse_range(visits, "Visits", "0-1500000")
    if not is_blank(days_old):
        out["days_old"] = parse_range(days_old, "Days old", "0-60")
    if words := parse_keywords(keywords):
        out["keywords"] = words
    return out


@app_commands.command(name="top", description="Games doing best: biggest CCU growth over the past day or week")
@app_commands.describe(
    period="Growth over the past day (default) or the past week",
    limit=f"How many games (max {MAX_LIST})",
    min_ccu=f"Ignore games with fewer players than this right now (default {TOP_MIN_CCU})",
    only_discord="Only games that have a Discord (default: yes)",
    ephemeral="Only you can see it (default: yes). Set to False to post it for everyone",
)
@app_commands.choices(period=PERIOD_CHOICES)
@app_commands.checks.cooldown(1, 5.0)
@scouts_only()
async def top_command(
    interaction: discord.Interaction,
    period: Optional[app_commands.Choice[str]] = None,
    limit: app_commands.Range[int, 1, MAX_LIST] = DEFAULT_LIMIT,
    min_ccu: app_commands.Range[int, 0, 10_000_000] = TOP_MIN_CCU,
    only_discord: bool = True,
    ephemeral: bool = True,
):
    await interaction.response.defer(ephemeral=ephemeral)
    sort = period.value if period else "growth_1d"
    params = {"limit": limit, "sort": sort, "min_ccu": min_ccu or None, "need_discord": only_discord}
    await respond(interaction, params, f"🚀 Top games · {'past week' if sort == 'growth_7d' else 'past day'}", ephemeral)


@app_commands.command(name="games", description="Ranked list of tracked games by CCU, visits, age, keywords or growth")
@app_commands.describe(
    limit=f"How many games (max {MAX_LIST})",
    ccu="(Optional) Players right now, as a range. Example: 500-2000",
    visits="(Optional) Total visits, as a range. Example: 0-1500000",
    days_old="(Optional) Game age in days, as a range. Example: 0-30",
    keywords="(Optional) Words in the game name, separated by a space",
    sort="What to rank by (default: highest CCU)",
    min_growth="(Optional) Only games grown at least this many % (uses 7d for '7d growth', else 1d)",
    only_discord="Only games that have a Discord (default: yes)",
    ephemeral="Only you can see it (default: yes). Set to False to post it for everyone",
)
@app_commands.choices(sort=SORT_CHOICES)
@app_commands.checks.cooldown(1, 5.0)
@scouts_only()
async def games_command(
    interaction: discord.Interaction,
    limit: app_commands.Range[int, 1, MAX_LIST] = DEFAULT_LIMIT,
    ccu: Optional[str] = None,
    visits: Optional[str] = None,
    days_old: Optional[str] = None,
    keywords: Optional[str] = None,
    sort: Optional[app_commands.Choice[str]] = None,
    min_growth: Optional[app_commands.Range[int, -100, 1_000_000]] = None,
    only_discord: bool = True,
    ephemeral: bool = True,
):
    try:
        params = _parse_common(ccu, visits, days_old, keywords)
    except InputError as e:
        return await interaction.response.send_message(str(e), ephemeral=True)
    params.update(limit=limit, sort=sort.value if sort else "ccu", min_growth=min_growth, need_discord=only_discord)
    await interaction.response.defer(ephemeral=ephemeral)
    await respond(interaction, params, "🔎 Games", ephemeral)


def register(bot):
    for cmd in (top_command, games_command):
        bot.tree.add_command(cmd)
