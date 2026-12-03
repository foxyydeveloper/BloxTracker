"""/ccu-graph: a game's CCU history drawn as a chart (Pillow, nothing is hosted) with 1d / 7d growth.

History comes from the watch samples (every 15 minutes), so any watched or auto-tracked game can be graphed.
"""

import asyncio
import math
import time
from datetime import datetime, timedelta, timezone, tzinfo
from io import BytesIO
from typing import Optional

import discord
from discord import app_commands
from PIL import Image, ImageDraw

import database as db
import feeds
from feeds import PLACE_RE, GameStatsError, fetch_game_data, fmt_growth, growth_from_samples, scouts_only
from tickets import LANCZOS, font

W, H, S = 960, 440, 2  # size in px, and the supersampling factor (drawn at 2x, shrunk for smooth edges)
L, R, T, B = 78, 28, 112, 52  # plot margins
GAP = 50 * 60  # a hole in the samples bigger than this breaks the line
BG, PANEL, GRID = (49, 51, 56), (43, 45, 49), (63, 65, 71)
WHITE, MUTED, LINE = (255, 255, 255), (148, 155, 164), (88, 101, 242)
AREA = tuple(int(b * 0.82 + l * 0.18) for b, l in zip(BG, LINE))
GREEN, RED = (87, 242, 135), (237, 66, 69)
PERIODS = [app_commands.Choice(name=n, value=v) for n, v in (("1 day", 1), ("3 days", 3), ("7 days", 7), ("14 days", 14))]


# ---------------------------------------------------------------- time
# Everything is drawn in IST (UTC+5:30). IST is a whole number of 15-minute steps away from UTC, so the
# :00 :15 :30 :45 sample marks are the same instants in both.

IST = timezone(timedelta(hours=5, minutes=30), "IST")
TZ_NAME = "IST"


def _ticks(t0: float, now: float, days: int, tz: tzinfo) -> list:
    """[(epoch, label)] on clean LOCAL times (every 4h / 12h / day / 2 days), not odd minutes like 03:12."""
    step_h = {1: 4, 3: 12, 7: 24}.get(days, 48)
    cur = datetime.fromtimestamp(t0, tz).replace(tzinfo=None, minute=0, second=0, microsecond=0)  # local wall clock
    cur = cur.replace(hour=cur.hour - cur.hour % step_h) if step_h < 24 else cur.replace(hour=0)
    out = []
    for _ in range(80):
        t = cur.replace(tzinfo=tz).timestamp()  # wall time -> epoch, so daylight saving is respected
        if t > now:
            break
        if t >= t0:
            local = cur
            out.append((t, local.strftime("%d %b" if local.hour == 0 or days > 4 else "%H:%M")))
        cur += timedelta(hours=step_h)
    return out


def _short(v: float) -> str:
    if v >= 1_000_000:
        return f"{v / 1_000_000:.1f}M".replace(".0M", "M")
    if v >= 10_000:
        return f"{v / 1000:.0f}k"
    if v >= 1000:
        return f"{v / 1000:.1f}k".replace(".0k", "k")
    return f"{v:.0f}"


def _fit(text: str, f, max_w: float) -> str:
    if f.getlength(text) <= max_w:
        return text
    while text and f.getlength(text + "...") > max_w:
        text = text[:-1]
    return text + "..."


def render_graph(name: str, samples: list, now: float, days: int, g1, g7, tz: tzinfo = IST) -> bytes:
    """PNG bytes of the CCU line for the last `days` days. samples = [(epoch, ccu)] oldest first."""
    t0 = now - days * 86400
    pts = [(t, c) for t, c in samples if t >= t0]
    im = Image.new("RGB", (W * S, H * S), BG)
    d = ImageDraw.Draw(im)

    vals = [c for _, c in pts]
    if vals:
        lo, hi = min(vals), max(vals)
        pad = max(2, (hi - lo) * 0.12)
        ymin, ymax = max(0, math.floor(lo - pad)), math.ceil(hi + pad)
    else:
        ymin, ymax = 0, 10
    if ymax - ymin < 4:
        ymax = ymin + 4

    def X(t):
        return (L + min(1.0, max(0.0, (t - t0) / (now - t0))) * (W - L - R)) * S

    def Y(v):
        return (H - B - (v - ymin) / (ymax - ymin) * (H - B - T)) * S

    # grid + axis labels
    fy, fx = font("regular", 13 * S), font("regular", 13 * S)
    for i in range(5):
        v = ymin + (ymax - ymin) * i / 4
        y = Y(v)
        d.line((L * S, y, (W - R) * S, y), fill=GRID, width=S)
        d.text(((L - 10) * S, y), _short(v), font=fy, fill=MUTED, anchor="rm")
    for t, label in _ticks(t0, now, days, tz):
        d.line((X(t), T * S, X(t), (H - B) * S), fill=GRID, width=S)
        d.text((X(t), (H - B + 14) * S), label, font=fx, fill=MUTED, anchor="ma")

    # the line, broken wherever samples are missing for a while
    segs, cur = [], []
    for p in pts:
        if cur and p[0] - cur[-1][0] > GAP:
            segs.append(cur)
            cur = []
        cur.append(p)
    if cur:
        segs.append(cur)
    paths = [[(X(t), Y(c)) for t, c in seg] for seg in segs]
    base = Y(ymin)
    for xy in paths:
        if len(xy) >= 2:
            d.polygon(xy + [(xy[-1][0], base), (xy[0][0], base)], fill=AREA)
    for xy in paths:
        if len(xy) >= 2:
            d.line(xy, fill=LINE, width=3 * S, joint="curve")
        else:
            x, y = xy[0]
            d.ellipse((x - 3 * S, y - 3 * S, x + 3 * S, y + 3 * S), fill=LINE)
    if paths:
        x, y = paths[-1][-1]
        d.ellipse((x - 5 * S, y - 5 * S, x + 5 * S, y + 5 * S), fill=LINE, outline=WHITE, width=2 * S)

    # growth pills (right side of the header)
    fl, fv = font("regular", 14 * S), font("bold", 16 * S)
    right, ph, py = (W - R) * S, 34 * S, 22 * S
    for label, pct in (("7d", g7), ("1d", g1)):
        text = "N/A" if pct is None else f"{abs(pct):.1f}%"
        wl, wv = fl.getlength(label), fv.getlength(text)
        aw, pad, gap = (12 * S if pct is not None else 0), 12 * S, 8 * S
        width = pad + wl + gap + (aw + 6 * S if aw else 0) + wv + pad
        x0 = right - width
        d.rounded_rectangle((x0, py, right, py + ph), 8 * S, fill=PANEL, outline=GRID, width=S)
        cy, x = py + ph / 2, x0 + pad
        d.text((x, cy), label, font=fl, fill=MUTED, anchor="lm")
        x += wl + gap
        color = MUTED
        if pct is not None:
            color, ah = (GREEN if pct >= 0 else RED), 10 * S
            top, bottom = cy - ah / 2, cy + ah / 2
            d.polygon([(x, bottom), (x + aw, bottom), (x + aw / 2, top)] if pct >= 0 else [(x, top), (x + aw, top), (x + aw / 2, bottom)], fill=color)
            x += aw + 6 * S
        d.text((x, cy), text, font=fv, fill=color if pct is not None else MUTED, anchor="lm")
        right = x0 - 10 * S

    # title + summary
    ft = font("bold", 28 * S)
    d.text((L * S, 20 * S), _fit(name, ft, right - L * S - 10 * S), font=ft, fill=WHITE, anchor="la")
    if vals:
        summary = f"Now {vals[-1]:,} CCU  ·  peak {max(vals):,}  ·  low {min(vals):,}  ·  avg {sum(vals) // len(vals):,}  ·  last {days}d, {TZ_NAME}"
    else:
        summary = f"No samples in the last {days}d yet (CCU is saved every 15 minutes)"
    d.text((L * S, 66 * S), summary, font=font("regular", 15 * S), fill=MUTED, anchor="la")

    out = BytesIO()
    im.resize((W, H), LANCZOS).save(out, "PNG", optimize=True)
    return out.getvalue()


@app_commands.command(name="ccu-graph", description="Graph a game's CCU history with 1d and 7d growth")
@app_commands.describe(
    game="Pick a tracked game from the list, or paste its Roblox link",
    period="How far back to draw (default: 1 day)",
    ephemeral="Only you can see the graph (default: yes). Set to False to post it for everyone",
)
@app_commands.choices(period=PERIODS)
@app_commands.checks.cooldown(1, 5.0)
@scouts_only()
async def ccu_graph(
    interaction: discord.Interaction, game: str, period: Optional[app_commands.Choice[int]] = None, ephemeral: bool = True
):
    await interaction.response.defer(ephemeral=ephemeral)

    async def say(text: str):
        await interaction.followup.send(text, ephemeral=True)

    days, text, watched = (period.value if period else 1), game.strip(), None
    if text.isdigit():
        watched = await db.watch(int(text)) if len(text) <= 18 else None  # 18 digits always fit SQLite's integer range
    elif PLACE_RE.search(text):
        try:
            g = (await fetch_game_data(text))["game"]
        except GameStatsError as e:
            return await say(str(e))
        if (watched := await db.watch(g["id"])) is None:  # not tracked yet (under the auto-track minimum): start now
            state = await feeds._start_watching(g, interaction.user.id)
            if state == "full":
                return await say(f"The watch list is full ({feeds.MAX_WATCHES} games), so I can't track this game.")
            return await say(
                f"👀 **{discord.utils.escape_markdown(g.get('name') or 'Unknown')}** wasn't tracked, so I started now. "
                f"CCU is saved every {feeds.WATCH_INTERVAL // 60} minutes: run this again in a while."
            )
    elif matches := await db.find_graph_games(interaction.user.id, text, 1):
        watched = await db.watch(matches[0]["uid"])
    if watched is None:
        return await say("I'm not tracking that game. Paste its Roblox link, or pick one from the list.")

    now = int(time.time())
    samples = await db.samples_for(watched["uid"], now - max(days, 8) * 86400)  # 8 days back so 7d growth always works
    g1, g7 = growth_from_samples(samples, now)
    png = await asyncio.to_thread(render_graph, watched["name"], samples, now, days, g1, g7, IST)
    name = discord.utils.escape_markdown(watched["name"])
    head = f"📈 **{name}**" + (f" · **{samples[-1][1]:,}** CCU now" if samples else "")
    await interaction.followup.send(
        f"{head}\n1d {fmt_growth(g1)} · 7d {fmt_growth(g7)}", file=discord.File(BytesIO(png), filename="ccu-graph.png"), ephemeral=ephemeral
    )


@ccu_graph.autocomplete("game")
async def _graph_games(interaction: discord.Interaction, current: str):
    if not feeds.is_scout(interaction.user):
        return []
    return [app_commands.Choice(name=w["name"][:100], value=str(w["uid"]))
            for w in await db.find_graph_games(interaction.user.id, current)]


def register(bot):
    bot.tree.add_command(ccu_graph)
