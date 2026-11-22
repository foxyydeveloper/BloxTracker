"""
Analytics.py - /analytics: private Overview benchmarks for Roblox experiences you can view.

Logic only. All drawing lives in AnalyticsUI.py (needs the fonts/ folder next to it).

Uses Roblox's Open Cloud Analytics Query API (beta):
  POST https://apis.roblox.com/analytics-query-api/v1/universes/{id}/metrics

Setup
  1. Create an Open Cloud API key with  universe-analytics > universe.analytics:read
     and add every experience you want under Access Permissions.
  2. Put the key in the ANALYTICS_KEY environment variable (never in the code).
  3. Put your Discord user ID(s) in ALLOWED_USER_IDS below.
  4. main.py: `from Analytics import register`, then `register(bot)` right after the bot is created.
  5. requirements.txt: Pillow (matplotlib is only needed once the line charts come back).

/analytics link:<game link> [public:True]
  -> 2 images: the Overview benchmarks for the latest day ("Daily") and for the latest 7 days ("7 days"),
     each compared with the period right before it.
"""
import asyncio
import math
import os
import re
from collections import namedtuple
from datetime import datetime, timedelta, timezone

import aiohttp
import discord
from discord import app_commands

from AnalyticsUI import (BenchmarkCard, fmt_minutes, fmt_percent, fmt_robux, render_benchmarks)
from utils import PLACE_RE, _get_json, _retry_after

# ----------------------------------------------------------------- config
ALLOWED_USER_IDS = [
    1546479900377223240,
    # 123456789012345678,   # <- your Discord user ID(s). Empty list = nobody can use the commands.
]
KEY_ENV = "ANALYTICS_KEY"
INCLUDE_TODAY = False         # False = stop at the last full UTC day (today's numbers are still partial)
MAX_PARALLEL = 4              # queries running at once (keeps Roblox from rate limiting)
LOOKBACK_DAYS = 30            # history pulled per metric (retention lags up to ~8 days, plus 2 x 7 day windows)
BASE = "https://apis.roblox.com/analytics-query-api"

# The two images: (key, header label, days in the window)
PERIODS = [("daily", "Daily", 1), ("7d", "7 days", 7)]

# Genre benchmark values are NOT in the Analytics Query API. Copy the 50th / 90th numbers from the Creator Hub
# "Benchmarks based on <genre> genre" card (units as shown there: minutes, % as 8.10, Robux). They are per genre
# and per period ("daily" = dropdown on Daily, "7d" = 7 day average). A genre or metric that's missing just
# shows the number without a bar. Roblox refreshes these over time, so re-copy them now and then.
# The bar position is estimated from these two numbers (log-normal fit, within a few points of Creator Hub).
# Optional 3rd number = the percentile Creator Hub shows when the value is exactly 0 (default 0).
BENCHMARKS = {
    "simulation": {
        "daily": {
            "AveragePlayTimeMinutesPerDAU": (11.7, 29.5),
            "ForwardD1Retention":           (8.10, 16.54),
            "ForwardD7Retention":           (0.62, 2.49, 22),
            "PayingUsersCVR":               (0.47, 2.01),
            "AverageRevenuePerPayingUser":  (67.1, 306.4),
            "RFYPlayThroughRate":           (1.94, 4.69),
        },
        "7d": {
            "AveragePlayTimeMinutesPerDAU": (12.0, 30.4),
            "ForwardD1Retention":           (7.58, 14.92),
            "ForwardD7Retention":           (0.69, 2.50, 5),
            "PayingUsersCVR":               (0.36, 1.74),
            "AverageRevenuePerPayingUser":  (59.1, 249.9, 2),
            "RFYPlayThroughRate":           (2.12, 4.26),
        },
    },
    "action": {
        "daily": {},  # not copied yet
        "7d": {
            "AveragePlayTimeMinutesPerDAU": (14.9, 40.1),
            "ForwardD1Retention":           (7.80, 14.03),
            "ForwardD7Retention":           (1.16, 3.29),
            "PayingUsersCVR":               (0.33, 1.56),
            "AverageRevenuePerPayingUser":  (120, 438),
            "RFYPlayThroughRate":           (1.48, 3.81),
        },
    },
}

# ----------------------------------------------------------------- overview cards
#   metric  = Open Cloud metric name      fmt   = how the number is written
#   pct     = a rate (0-1 values are scaled x100)
#   robux   = Robux icon before the number   info = (i) icon on the card
Spec = namedtuple("Spec", "title metric fmt pct robux info")
OVERVIEW = [
    Spec("Average playtime", "AveragePlayTimeMinutesPerDAU", fmt_minutes, False, False, False),
    Spec("Day 1 retention", "ForwardD1Retention", fmt_percent, True, False, False),
    Spec("Day 7 retention", "ForwardD7Retention", fmt_percent, True, False, True),
    Spec("Payer conversion rate", "PayingUsersCVR", fmt_percent, True, False, False),
    Spec("Average revenue per paying user", "AverageRevenuePerPayingUser", fmt_robux, False, True, False),
    Spec("Play through rate", "RFYPlayThroughRate", fmt_percent, True, False, True),
]


DAU_SPEC = Spec("Daily active users", "DailyActiveUsers", str, False, False, False)  # used as the weight per day


def _dau_weights(pts):
    """[(datetime, dau)] -> {date: dau}, or None when we couldn't get it (then plain averages are used)."""
    return {t.date(): v for t, v in pts} if pts else None


# ----------------------------------------------------------------- API client
class AnalyticsError(Exception):
    pass


class NoAccess(AnalyticsError):
    pass


class MetricError(AnalyticsError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _key() -> str:
    return (os.getenv(KEY_ENV) or "").strip().strip("\"'")


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _ts(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(timezone.utc)


def _err_code(data: dict):
    err = data.get("error")
    return err.get("code") if isinstance(err, dict) else data.get("code")


async def _once(session, method, url, headers, body=None):
    async with session.request(method, url, headers=headers, json=body) as r:
        try:
            data = await r.json(content_type=None)
        except Exception:
            data = {}
        return r.status, (data if isinstance(data, dict) else {}), _retry_after(r)


async def _call(session, sem, key, uid, body) -> list:
    """POST one metrics query (handles retries, 429s and the 202 'poll me' flow). Returns response.values."""
    headers = {"x-api-key": key}
    url = f"{BASE}/v1/universes/{uid}/metrics"
    async with sem:
        status, data = 0, {}
        for attempt in range(4):
            status, data, wait = await _once(session, "POST", url, headers, body)
            if status == 429 and _err_code(data) != 3000 and attempt < 3:
                await asyncio.sleep(min(wait, 10))
                continue
            if status in (500, 503, 504) and attempt < 3:
                await asyncio.sleep(2 * (attempt + 1))
                continue
            break
        if status in (401, 403):
            raise NoAccess("The key can't read this experience.")
        if status == 404:
            raise AnalyticsError("Roblox says that experience doesn't exist.")
        if status >= 400:
            err = data.get("error") if isinstance(data.get("error"), dict) else data
            code = err.get("code")
            msg = err.get("message") or f"HTTP {status}"
            if code == 3000 or status == 429:
                msg = "Too much data for one query."
            raise MetricError(code, msg)

        for _ in range(25):  # long-running query: poll until it's done
            if data.get("done") or "response" in data or data.get("error"):
                break
            await asyncio.sleep(1.5)
            status, data, _w = await _once(session, "GET", f"{BASE}/{data.get('path', '')}", headers)
            if status in (401, 403):
                raise NoAccess("The key can't read this experience.")
            if status >= 400:
                raise AnalyticsError(f"Polling the query failed (HTTP {status}).")
        if data.get("error"):
            err = data["error"]
            raise MetricError(err.get("code"), err.get("message") or "query failed")
        if not (data.get("done") or "response" in data):
            raise AnalyticsError("The query took too long.")
        return (data.get("response") or {}).get("values") or []


def _parse(values: list) -> list:
    """-> [(datetime, value), ...] of the first series; text-valued points are ignored."""
    if not values:
        return []
    pts = []
    for p in values[0].get("dataPoints") or []:
        if p.get("stringValues") or p.get("value") is None or not p.get("time"):
            continue
        try:
            pts.append((_ts(p["time"]), float(p["value"])))
        except (ValueError, TypeError):
            continue
    pts.sort(key=lambda x: x[0])
    return pts


async def fetch_series(session, sem, key, uid, spec: Spec, end: datetime) -> list:
    """Daily points for one overview metric: [(datetime, value), ...] (rates shown as percentages)."""
    body = {"metric": spec.metric, "granularity": "OneDay",
            "startTime": _iso(end - timedelta(days=LOOKBACK_DAYS)), "endTime": _iso(end)}
    pts = _parse(await _call(session, sem, key, uid, body))
    if spec.pct and pts and 0 < max(abs(v) for _, v in pts) <= 1.0:  # Roblox may send rates as 0-1
        pts = [(t, v * 100) for t, v in pts]
    return pts


# ----------------------------------------------------------------- numbers
# Retention is only known a day or more after the fact, so those metrics end on their own last day.
LAGGING = {"ForwardD1Retention", "ForwardD7Retention"}
# Days with no payers can be missing from the API instead of 0, Creator Hub shows them as 0.
ZERO_IF_EMPTY = {"PayingUsersCVR", "AverageRevenuePerPayingUser", "ForwardD7Retention"}


def _window(pts, end_day, days, zero_if_empty=False, weights=None):
    """Average over the `days` calendar days ending at end_day (UTC).
    With `weights` (date -> daily active users) each day counts by its player count, like Creator Hub's
    "7 day average", so a launch day with 5 testers doesn't weigh as much as a day with 2,500 players."""
    lo = end_day - timedelta(days=days - 1)
    num = den = 0.0
    for t, v in pts:
        d = t.date()
        if lo <= d <= end_day:
            w = 1.0 if weights is None else weights.get(d, 0.0)
            num += w * v
            den += w
    if den > 0:
        return num / den
    return 0.0 if zero_if_empty else None


def _end_days(series: dict) -> dict:
    """metric -> last calendar day to use. Normal metrics share the newest day Roblox has data for."""
    fresh = [pts[-1][0].date() for m, pts in series.items() if pts and m not in LAGGING]
    shared = max(fresh) if fresh else None
    return {m: (pts[-1][0].date() if (m in LAGGING or shared is None) else shared)
            for m, pts in series.items() if pts}


def _change(cur, prev):
    """% change. Creator Hub shows 0.0% when there's nothing to compare with, so that's what we return."""
    if cur is None:
        return None
    if prev is None or prev == 0:
        return 0.0
    return (cur - prev) / abs(prev) * 100


def estimate_percentile(v, p50, p90, zero_pct=0.0):
    """Position among the genre from its 50th/90th values (log-normal fit; matches Creator Hub within a few points)."""
    if v is None or p50 is None or p90 is None or p50 <= 0 or p90 <= p50:
        return None
    if v <= 0:
        return float(zero_pct)
    sigma = math.log(p90 / p50) / 1.2816  # z of the 90th percentile
    z = math.log(v / p50) / sigma
    return 100 * 0.5 * (1 + math.erf(z / math.sqrt(2)))


def build_cards(series: dict, bench: dict, days: int, weights=None) -> list:
    """One BenchmarkCard per overview metric: the latest `days` calendar days vs the same span a week earlier."""
    ends = _end_days(series)
    shared = max(ends.values()) if ends else None
    # ARPPU is an average per paying user, so each day counts by its number of payers (DAU x payer rate).
    cvr = {t.date(): v for t, v in series.get("PayingUsersCVR", [])}
    payer_w = {d: n * cvr.get(d, 0.0) for d, n in weights.items()} if weights is not None else None
    cards = []
    for spec in OVERVIEW:
        pts = series.get(spec.metric) or []
        zero = spec.metric in ZERO_IF_EMPTY
        end = ends.get(spec.metric) or (shared if zero else None)
        w = payer_w if spec.metric == "AverageRevenuePerPayingUser" else weights
        c = _window(pts, end, days, zero, w) if end else None
        # Creator Hub compares with the same span one week earlier (0.0% when that week has no data).
        p = _window(pts, end - timedelta(days=7), days, zero, w) if end else None
        card = BenchmarkCard(spec.title, spec.fmt(c) if c is not None else "-", _change(c, p),
                             info=False, robux=spec.robux)
        b = bench.get(spec.metric)
        if b and c is not None:
            card.p50, card.p90 = spec.fmt(b[0]), spec.fmt(b[1])
            card.percentile = estimate_percentile(c, b[0], b[1], b[2] if len(b) > 2 else 0.0)
            # The (i) icon shows up when the value is below the genre's 50th (never on revenue per payer).
            card.info = c < b[0] and spec.metric != "AverageRevenuePerPayingUser"
        cards.append(card)
    return cards


# ----------------------------------------------------------------- helpers
def _allowed(interaction) -> bool:
    return interaction.user.id in ALLOWED_USER_IDS


async def resolve_universe(session, link: str) -> int:
    link = link.strip()
    if link.isdigit():
        return int(link)  # a bare number is treated as a universe ID
    m = re.search(r"experiences/(\d+)", link)  # Creator Dashboard link (that number IS the universe ID)
    if m:
        return int(m.group(1))
    m = PLACE_RE.search(link)
    if not m:
        raise AnalyticsError("Send a Roblox game link, a Creator Dashboard link, or a universe ID.")
    try:
        data = await _get_json(session, f"https://apis.roblox.com/universes/v1/places/{m.group(1)}/universe")
    except Exception as e:
        raise AnalyticsError(f"Couldn't look up that game ({e}).")
    uid = data.get("universeId")
    if not uid:
        raise AnalyticsError("I couldn't find that game.")
    return int(uid)


async def game_info(session, uid):
    """-> (name, icon url, genre). Anything Roblox doesn't give us comes back as a fallback / None."""
    name, icon, genre = f"Universe {uid}", None, None
    try:
        d = await _get_json(session, "https://games.roblox.com/v1/games", universeIds=uid)
        g = d["data"][0]
        name = g["name"]
        genre = g.get("genre_l1") or g.get("genre")
    except Exception:
        pass
    try:
        d = await _get_json(session, "https://thumbnails.roblox.com/v1/games/icons",
                            universeIds=uid, size="150x150", format="Png")
        icon = d["data"][0]["imageUrl"]
    except Exception:
        pass
    if genre and genre.strip().lower() in ("all", "default", ""):
        genre = None
    return name, icon, (genre.strip().lower() if genre else None)


def _end_time() -> datetime:
    today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    return today + timedelta(days=1) if INCLUDE_TODAY else today


async def _probe(session, sem, key, uid, end):
    """One tiny query first, so a key with no access fails fast instead of 6 times."""
    try:
        await _call(session, sem, key, uid, {"metric": "DailyActiveUsers", "granularity": "OneDay",
                                             "startTime": _iso(end - timedelta(days=2)), "endTime": _iso(end)})
    except NoAccess:
        raise
    except AnalyticsError:
        pass  # a data/metric problem, not an access one: the real queries will report it


# ----------------------------------------------------------------- commands
@app_commands.command(name="analytics", description="Overview benchmarks for a Roblox experience you can view")
@app_commands.describe(
    link="Roblox game link (a Creator Dashboard link or universe ID also works)",
    public="Post it in the channel for everyone (default: only you see it)",
)
async def analytics(interaction: discord.Interaction, link: str, public: bool = False):
    if not _allowed(interaction):
        await interaction.response.send_message("You're not allowed to use this command.", ephemeral=True)
        return
    key = _key()
    if not key:
        await interaction.response.send_message(f"`{KEY_ENV}` isn't set on the bot.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=not public)

    end = _end_time()
    sem = asyncio.Semaphore(MAX_PARALLEL)
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as session:
            uid = await resolve_universe(session, link)
            (name, icon, genre), _ = await asyncio.gather(
                game_info(session, uid),
                _probe(session, sem, key, uid, end),
            )
            outcomes = await asyncio.gather(*[fetch_series(session, sem, key, uid, spec, end)
                                              for spec in OVERVIEW + [DAU_SPEC]], return_exceptions=True)
    except NoAccess:
        await interaction.followup.send(
            "The API key can't read analytics for that experience.\n"
            "Open the key on the Creator Hub, add the experience under **Access Permissions**, "
            "enable `universe.analytics:read`, and save. The key's owner also needs analytics access to it.",
            ephemeral=True)
        return
    except AnalyticsError as e:
        await interaction.followup.send(str(e), ephemeral=True)
        return
    except (aiohttp.ClientError, asyncio.TimeoutError):
        await interaction.followup.send("Couldn't reach Roblox right now, try again later.", ephemeral=True)
        return

    weights = _dau_weights(outcomes[-1] if isinstance(outcomes[-1], list) else None)
    series, skipped = {}, []
    for spec, out in zip(OVERVIEW, outcomes):
        if isinstance(out, NoAccess):
            await interaction.followup.send("The API key lost access to that experience.", ephemeral=True)
            return
        if isinstance(out, Exception):
            skipped.append(f"{spec.title}: {str(out)[:80]}")
        elif not out:
            skipped.append(f"{spec.title}: no data")
        else:
            series[spec.metric] = out
    if not series:
        await interaction.followup.send("No data came back for that experience.\n" + "\n".join(skipped[:10]),
                                        ephemeral=True)
        return

    title = f"Benchmarks based on {genre} genre" if genre else "Benchmarks"
    embeds, files = [], []
    for i, (pkey, label, days) in enumerate(PERIODS):
        cards = build_cards(series, (BENCHMARKS.get(genre) or {}).get(pkey, {}), days, weights)
        try:
            png = await asyncio.to_thread(render_benchmarks, cards, title=title, period=label)
        except Exception as e:
            print(f"[analytics] render failed: {e!r}")
            await interaction.followup.send(f"Couldn't draw the {label} image: {str(e)[:200]}", ephemeral=True)
            return
        fname = f"overview_{pkey}.png"
        files.append(discord.File(fp=_buf(png), filename=fname))
        embed = discord.Embed(color=0x5865F2)
        if i == 0:
            embed.title = f"{name} · Overview"
            embed.description = f"**Universe ID:** ``{uid}``"
            if icon:
                embed.set_thumbnail(url=icon)
        embed.set_image(url=f"attachment://{fname}")
        embeds.append(embed)

    notes = []
    if not BENCHMARKS.get(genre):
        notes.append(f"No benchmark values saved for the {genre or 'unknown'} genre yet, so no percentile bars "
                     "(add them to BENCHMARKS in Analytics.py).")
    if skipped:
        notes.append("Skipped: " + "; ".join(skipped))
    if notes:
        embeds[-1].set_footer(text="\n".join(notes)[:2000])

    try:
        await interaction.followup.send(embeds=embeds, files=files, ephemeral=not public)
    except discord.HTTPException as e:
        print(f"[analytics] send failed: {e.status} {e.text}")
        await interaction.followup.send(f"Couldn't post the images (Discord error {e.status}).", ephemeral=True)


def _buf(data: bytes):
    from io import BytesIO
    return BytesIO(data)


@app_commands.command(name="analyticstest", description="Debug: show the raw Roblox analytics response")
@app_commands.describe(link="Roblox game link, Creator Dashboard link or universe ID",
                       metric="Metric name (default DailyActiveUsers)", days="Days to ask for (default 7)")
async def analyticstest(interaction: discord.Interaction, link: str,
                        metric: str = "DailyActiveUsers", days: app_commands.Range[int, 1, 1460] = 7):
    if not _allowed(interaction):
        await interaction.response.send_message("You're not allowed to use this command.", ephemeral=True)
        return
    key = _key()
    if not key:
        await interaction.response.send_message(f"`{KEY_ENV}` isn't set on the bot.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    end = _end_time()
    body = {"metric": metric, "granularity": "OneDay",
            "startTime": _iso(end - timedelta(days=days)), "endTime": _iso(end)}
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as session:
            uid = await resolve_universe(session, link)
            status, data, _w = await _once(session, "POST", f"{BASE}/v1/universes/{uid}/metrics",
                                           {"x-api-key": key}, body)
    except AnalyticsError as e:
        await interaction.followup.send(str(e), ephemeral=True)
        return
    except (aiohttp.ClientError, asyncio.TimeoutError) as e:
        await interaction.followup.send(f"Request failed: {e}", ephemeral=True)
        return
    import json
    text = json.dumps(data, indent=1)
    if len(text) > 1700:
        text = text[:1700] + "\n... (cut)"
    await interaction.followup.send(f"universe `{uid}` · HTTP {status}\n```json\n{text}\n```", ephemeral=True)


@app_commands.command(name="analyticsdump", description="Debug: per-day values the overview is built from")
@app_commands.describe(link="Roblox game link, Creator Dashboard link or universe ID")
async def analyticsdump(interaction: discord.Interaction, link: str):
    if not _allowed(interaction):
        await interaction.response.send_message("You're not allowed to use this command.", ephemeral=True)
        return
    key = _key()
    if not key:
        await interaction.response.send_message(f"`{KEY_ENV}` isn't set on the bot.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    end, sem = _end_time(), asyncio.Semaphore(MAX_PARALLEL)
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as session:
            uid = await resolve_universe(session, link)
            outs = await asyncio.gather(*[fetch_series(session, sem, key, uid, sp, end)
                                          for sp in OVERVIEW + [DAU_SPEC]], return_exceptions=True)
    except AnalyticsError as e:
        await interaction.followup.send(str(e), ephemeral=True)
        return
    allspecs = OVERVIEW + [DAU_SPEC]
    series = {sp.metric: o for sp, o in zip(allspecs, outs) if isinstance(o, list) and o}
    weights = _dau_weights(series.get("DailyActiveUsers"))
    days = sorted({t.date() for pts in series.values() for t, _ in pts})[-10:]
    names = ["Play", "D1", "D7", "Pay", "ARPPU", "PTR", "DAU"]
    lines = ["date  " + "".join(f"{n:>7}" for n in names)]
    for d in days:
        row = []
        for sp in allspecs:
            v = next((v for t, v in series.get(sp.metric, []) if t.date() == d), None)
            row.append(f"{v:7.2f}" if v is not None else "      -")
        lines.append(f"{d:%m-%d} " + "".join(row))
    ends = _end_days({m: p for m, p in series.items() if m != "DailyActiveUsers"})

    def agg(w):
        cards = build_cards(series, {}, 7, w)
        return "".join(f"{c.value.split()[0].rstrip('%'):>7}" for c in cards)
    lines.append("7d    " + agg(None) + "   <- plain mean")
    lines.append("7d    " + agg(weights) + "   <- weighted (used)")
    lines.append("ends: " + " ".join(f"{ends[sp.metric]:%m-%d}" for sp in OVERVIEW if sp.metric in ends))
    await interaction.followup.send(f"universe `{uid}`\n```\n" + "\n".join(lines)[:1850] + "\n```", ephemeral=True)


def register(bot):
    """Call once from main.py, before the bot starts (commands are synced in setup_hook)."""
    bot.tree.add_command(analytics)
    bot.tree.add_command(analyticstest)
    bot.tree.add_command(analyticsdump)
    if not ALLOWED_USER_IDS:
        print("[analytics] ALLOWED_USER_IDS is empty, so nobody can use /analytics yet.")
    if not _key():
        print(f"[analytics] {KEY_ENV} is not set.")
