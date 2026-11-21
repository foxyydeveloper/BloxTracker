"""
analytics.py - /analytics: private analytics graphs for Roblox experiences you can view.

Uses Roblox's Open Cloud Analytics Query API (beta):
  POST https://apis.roblox.com/analytics-query-api/v1/universes/{id}/metrics

Setup
  1. Create an Open Cloud API key with  universe-analytics > universe.analytics:read
     and add every experience you want under Access Permissions.
  2. Put the key in the ANALYTICS_KEY environment variable (never in the code).
  3. Put your Discord user ID(s) in ALLOWED_USER_IDS below.
  4. main.py: `from analytics import register`, then `register(bot)` right after the bot is created.
  5. requirements.txt: add  matplotlib
"""
import asyncio
import os
import re
from collections import namedtuple
from datetime import datetime, timedelta, timezone
from io import BytesIO

import aiohttp
import discord
from discord import app_commands

from utils import PLACE_RE, _get_json, _retry_after

# ----------------------------------------------------------------- config
ALLOWED_USER_IDS = [
  1546479900377223240
    # 123456789012345678,   # <- your Discord user ID(s). Empty list = nobody can use the commands.
]
KEY_ENV = "ANALYTICS_KEY"
DEFAULT_DAYS = 7              # default window; the "previous period" of the same length is drawn dashed
INCLUDE_TODAY = False         # False = stop at the last full UTC day (today's numbers are still partial)
MAX_PARALLEL = 4              # queries running at once (keeps Roblox from rate limiting)
CHARTS_PER_IMAGE = 8          # graphs per image; bigger groups are split over several images
MAX_BREAKDOWN_SERIES = 8      # lines drawn when you use the breakdown option
BASE = "https://apis.roblox.com/analytics-query-api"

ACCENT = "#5865F2"
BG, PANEL, FG, MUTED, GRID = "#1e1f22", "#2b2d31", "#dbdee1", "#80848e", "#3a3c42"
PALETTE = ["#5865F2", "#57F287", "#FEE75C", "#EB459E", "#ED4245", "#3BA5F2", "#F0883E", "#9B84EE"]

# ----------------------------------------------------------------- metric catalog
# kind  = how the period is summarised in the text: sum / avg / max / last
# days  = how much history Roblox keeps for it   zero = missing days mean 0 (counts)
# pct   = a rate (shown as %; 0-1 values are scaled x100)
Spec = namedtuple("Spec", "metric label kind days grans zero pct")
_D = frozenset({"OneDay"})
_DW = frozenset({"OneDay", "OneWeek"})
_DWM = frozenset({"OneDay", "OneWeek", "OneMonth"})


def S(metric, label, kind="avg", days=1468, grans=_D, zero=False, pct=False):
    return Spec(metric, label, kind, days, grans, zero, pct)


_RFY = [
    ("RFYPlayThroughRate", "Play-through rate"),
    ("RFYDuration0To60", "First-play bounce (0-60s)"),
    ("RFYDuration61To180", "First-play bounce (61-180s)"),
    ("RFYD1Playtime", "Playtime/user (day 1)"),
    ("RFYD2To7Playtime", "Playtime/user (days 2-7)"),
    ("RFYD8To28Playtime", "Playtime/user (days 8-28)"),
    ("RFYD2To7PlayDays", "Play days/user (days 2-7)"),
    ("RFYD8To28PlayDays", "Play days/user (days 8-28)"),
    ("RFYD1CoplayDays", "Co-play days/user (day 1)"),
    ("RFYD2To7CoplayDays", "Co-play days/user (days 2-7)"),
    ("RFYD8To28CoplayDays", "Co-play days/user (days 8-28)"),
    ("RFYD1QualifiedPlaySessions", "Qualified sessions/user (day 1)"),
    ("RFYD2To7QualifiedPlaySessions", "Qualified sessions/user (days 2-7)"),
    ("RFYD8To28QualifiedPlaySessions", "Qualified sessions/user (days 8-28)"),
    ("RFYD1SpendDay", "Spend days/user (day 1)"),
    ("RFYD2To7SpendDays", "Spend days/user (days 2-7)"),
    ("RFYD8To28SpendDays", "Spend days/user (days 8-28)"),
    ("RFYD1RobuxSpend", "Robux spent/user (day 1)"),
    ("RFYD2To7RobuxSpend", "Robux spent/user (days 2-7)"),
    ("RFYD8To28RobuxSpend", "Robux spent/user (days 8-28)"),
]

_CORE = {
    "engagement": ("Engagement", [
        S("DailyActiveUsers", "Daily active users", "avg", grans=_DWM, zero=True),
        S("MonthlyActiveUsers", "Monthly active users", "last"),
        S("Visits", "Visits (sessions)", "sum", grans=_DWM, zero=True),
        S("TotalPlayTimeHours", "Playtime (hours)", "sum", grans=_DWM, zero=True),
        S("AveragePlayTimeMinutesPerDAU", "Avg playtime per DAU (min)", "avg", grans=_DWM),
        S("AverageSessionLengthMinutes", "Avg session length (min)", "avg", grans=_DWM),
    ]),
    "retention": ("Retention", [
        S("ForwardD1Retention", "Day 1 retention", pct=True),
        S("ForwardD7Retention", "Day 7 retention", pct=True),
        S("ForwardD30Retention", "Day 30 retention", pct=True),
        S("DauMauStickiness", "Stickiness (DAU/MAU)", pct=True),
    ]),
    "monetization": ("Monetization", [
        S("DailyRevenue", "Revenue (Robux)", "sum", grans=_DWM, zero=True),
        S("PayingUsers", "Paying users", "avg", grans=_DWM, zero=True),
        S("PayingUsersCVR", "Payer conversion", "avg", grans=_DWM, pct=True),
        S("AverageRevenuePerPayingUser", "ARPPU (Robux)", "avg", grans=_DWM),
        S("AverageRevenuePerUser", "ARPDAU (Robux)", "avg", grans=_DWM),
    ]),
    "acquisition": ("Acquisition", [
        S("UniqueUsersWithImpressions", "Users with impressions", "avg", zero=True),
        S("UniqueUsersWithClicks", "Users with detail page visits", "avg", zero=True),
        S("UniqueUsersWithPlaySessions", "Users with plays", "avg", grans=_DW, zero=True),
        S("QualifiedUniqueUsersWithPlaySessions", "Users with qualified plays", "avg", grans=_DW, zero=True),
        S("ImpressionCVR", "Impression CTR", pct=True),
        S("ClickCVR", "Detail page CTR", pct=True),
        S("EndToEndCVR", "Play rate per user", pct=True),
        S("QualifiedEndToEndCVR", "Qualified play-through rate", pct=True),
    ]),
    "recommendations": ("Home recommendation signals", [S(m, l) for m, l in _RFY]),
    "performance": ("Performance (28 days max)", [
        S("PeakConcurrentPlayers", "Peak concurrent players", "max", 28),
        S("ClientFpsAvg", "Client FPS (avg)", "avg", 28),
        S("ClientCrashRate15m", "Client crash rate", "avg", 28),
        S("ClientCrashCount", "Client crashes", "sum", 28, zero=True),
        S("ClientMemoryUsageAvg", "Client memory (avg)", "avg", 28),
        S("ClientCpuTimeAvg", "Client CPU time (avg)", "avg", 28),
        S("ServerFrameRateAvg", "Server frame rate (avg)", "avg", 28),
        S("CpuTimeAvg", "Server CPU time (avg)", "avg", 28),
        S("CpuCoreUtilization", "CPU core utilization", "avg", 28),
        S("ServerCrashCount", "Server crashes", "sum", 28, zero=True),
        S("OomUnexpectedExits", "Out-of-memory exits", "sum", 28, zero=True),
        S("SessionDurationSecondsAvg", "Session duration (s, avg)", "avg", 28),
    ]),
    "economy": ("Economy (needs economy events)", [
        S("EconomyAverageWalletBalance", "Avg wallet balance", "avg", grans=_DWM),
        S("EconomyTransactionAmount", "Transaction amount", "sum", grans=_DWM, zero=True),
        S("EconomyTransactionCount", "Transactions", "sum", grans=_DWM, zero=True),
    ]),
    "ads": ("Ads", [
        S("AdsPublisherReportingTotalImpressions", "Ad impressions", "sum", zero=True),
        S("AdsPublisherReportingTotalRevenueRobux", "Ad revenue (Robux)", "sum", zero=True),
        S("AdsPublisherReportingVideo2DImpressions", "Rewarded video impressions", "sum", zero=True),
        S("AdsPublisherReportingVideo2DRevenueRobux", "Rewarded video earnings", "sum", zero=True),
        S("AdsPublisherReportingVideo2DDailyUniqueViewer", "Rewarded video viewers", "avg", zero=True),
        S("AdsPublisherReportingVideo2DEpmNoUnvalidatedPc", "Rewarded video EPM", "avg"),
    ]),
    "safety": ("Safety", [
        S("TotalAbuseReports", "Abuse reports", "sum", zero=True),
        S("UniqueAbuseReportSubmittersPer1000PlaytimeHours", "Report submitters / 1k hours", "avg"),
    ]),
    "services": ("Data stores & memory stores (28 days max)", [
        S("DataStoreReadRequests", "DataStore reads", "sum", 28, zero=True),
        S("DataStoreWriteRequests", "DataStore writes", "sum", 28, zero=True),
        S("DataStoreStorageUsageBytes", "DataStore storage (bytes)", "last", 28),
        S("MemoryStoreMemoryUsageBytes", "MemoryStore memory (bytes)", "last", 28),
    ]),
    "thumbnails": ("Thumbnails (30 days max)", [
        S("ThumbnailImpressions", "Thumbnail impressions", "sum", 30, zero=True),
        S("ThumbnailQualifiedPlays", "Thumbnail qualified plays", "sum", 30, zero=True),
        S("ThumbnailQualifiedPTR", "Thumbnail qualified PTR", "avg", 30),
    ]),
}
CATALOG = {s.metric: s for _, specs in _CORE.values() for s in specs}
GROUPS = {
    "overview": ("Overview", [CATALOG[m] for m in (
        "DailyActiveUsers", "Visits", "DailyRevenue",
        "PeakConcurrentPlayers", "ForwardD1Retention", "AverageSessionLengthMinutes")]),
    **_CORE,
}
BREAKDOWNS = ["Platform", "Country", "AgeGroupV2", "Gender", "OperatingSystem", "IsNewUser", "Locale",
              "AcquisitionSource", "UserSegmentationPayerStatus"]
GRANULARITIES = {"Daily": "OneDay", "Weekly": "OneWeek", "Monthly": "OneMonth"}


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
                msg = "Too much data for one query. Use fewer days or weekly granularity."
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
    """-> [(label, [(datetime, value), ...]), ...] ; text-valued points are ignored."""
    out = []
    for v in values:
        label = ", ".join(str(b.get("displayValue") or b.get("value")) for b in v.get("breakdowns") or [])
        pts = []
        for p in v.get("dataPoints") or []:
            if p.get("stringValues") or p.get("value") is None or not p.get("time"):
                continue
            try:
                pts.append((_ts(p["time"]), float(p["value"])))
            except (ValueError, TypeError):
                continue
        pts.sort(key=lambda x: x[0])
        out.append((label, pts))
    return out


def _fill(points, a, b):
    """Roblox leaves out days with no activity: for count metrics treat those as 0."""
    have = dict(points)
    out, t = [], a
    while t < b:
        out.append((t, have.get(t, 0.0)))
        t += timedelta(days=1)
    return out


async def fetch_metric(session, sem, key, uid, spec, days, gran, end, breakdown=""):
    days_eff = min(days, spec.days)
    g = gran if gran in spec.grans else "OneDay"
    start = end - timedelta(days=days_eff)
    prev_start = max(start - timedelta(days=days_eff), end - timedelta(days=spec.days))

    def span_ok(s):  # ranges over two years only allow weekly/monthly buckets
        return (end - s).days <= 730 or g in ("OneWeek", "OneMonth")

    if not span_ok(start):
        if "OneWeek" in spec.grans:
            g = "OneWeek"
        else:
            days_eff, start = 730, end - timedelta(days=730)
    if breakdown or not span_ok(prev_start):
        prev_start = start  # no previous-period comparison

    series = None
    for _ in range(2):
        body = {"metric": spec.metric, "granularity": g,
                "startTime": _iso(prev_start), "endTime": _iso(end)}
        if breakdown:
            body["breakdown"] = [breakdown]
        try:
            series = _parse(await _call(session, sem, key, uid, body))
            break
        except MetricError as e:
            if e.code == 2001 and "granularity" in str(e).lower() and g != "OneDay":
                g = "OneDay"  # that metric can't do weekly/monthly: fall back
                continue
            raise
    series = [(l, p) for l, p in (series or []) if p]

    if spec.pct:  # Roblox may send rates as 0-1: show them as percentages
        top = max((abs(v) for _, p in series for _, v in p), default=0)
        if 0 < top <= 1.0:
            series = [(l, [(t, v * 100) for t, v in p]) for l, p in series]
    if spec.zero and g == "OneDay" and series:
        series = [(l, _fill(p, prev_start, end)) for l, p in series]
    if breakdown:
        series.sort(key=lambda s: -sum(v for t, v in s[1] if t >= start))
        series = series[:MAX_BREAKDOWN_SERIES]

    return {"spec": spec, "gran": g, "series": series, "start": start, "prev_start": prev_start,
            "end": end, "days": days_eff, "breakdown": breakdown,
            "has_prev": prev_start < start}


# ----------------------------------------------------------------- numbers
def _fmt(v, pct=False) -> str:
    if v is None:
        return "-"
    if pct:
        return f"{v:.1f}%"
    a = abs(v)
    if a >= 1e9:
        return f"{v / 1e9:.2f}B"
    if a >= 1e6:
        return f"{v / 1e6:.2f}M"
    if a >= 1e4:
        return f"{v / 1e3:.1f}K"
    if a >= 100:
        return f"{v:,.0f}"
    return f"{v:.2f}".rstrip("0").rstrip(".") or "0"


def _agg(vals, kind):
    if not vals:
        return None
    if kind == "sum":
        return sum(vals)
    if kind == "max":
        return max(vals)
    if kind == "last":
        return vals[-1]
    return sum(vals) / len(vals)


def _delta(cur, prev) -> str:
    if cur is None or not prev:
        return ""
    d = (cur - prev) / abs(prev) * 100
    if abs(d) < 0.05:
        return " ▬ 0%"
    return f" {'▲' if d > 0 else '▼'} {abs(d):.1f}%"


_KIND_WORD = {"sum": "total", "avg": "avg", "max": "peak", "last": "latest"}


def _cur_prev(res, pts):
    cur = [v for t, v in pts if t >= res["start"]]
    prev = [v for t, v in pts if res["prev_start"] <= t < res["start"]] if res["has_prev"] else []
    return cur, prev


def _line(res) -> str:
    spec = res["spec"]
    if not res["series"]:
        return ""
    if res["breakdown"]:
        parts = []
        for label, pts in res["series"]:
            cur, _ = _cur_prev(res, pts)
            parts.append(f"{label or '?'}: {_fmt(_agg(cur, spec.kind), spec.pct)}")
        return f"**{spec.label}** ({_KIND_WORD[spec.kind]}) · " + " · ".join(parts)
    cur, prev = _cur_prev(res, res["series"][0][1])
    c, p = _agg(cur, spec.kind), _agg(prev, spec.kind)
    return f"**{spec.label}**: {_fmt(c, spec.pct)} *{_KIND_WORD[spec.kind]}*{_delta(c, p)}"


# ----------------------------------------------------------------- charts
def _render(results: list) -> bytes:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.dates as mdates
    import matplotlib.pyplot as plt
    from matplotlib.ticker import FuncFormatter

    n = len(results)
    cols = 1 if n == 1 else 2
    rows = -(-n // cols)
    fig, axes = plt.subplots(rows, cols, figsize=(6.4 * cols, (4.2 if n == 1 else 2.9) * rows),
                             dpi=110, squeeze=False)
    fig.patch.set_facecolor(BG)
    flat = list(axes.flat)
    for ax in flat[n:]:
        ax.axis("off")

    for ax, res in zip(flat, results):
        spec, start = res["spec"], res["start"]
        shift = res["start"] - res["prev_start"]
        ax.set_facecolor(PANEL)
        for sp in ("top", "right"):
            ax.spines[sp].set_visible(False)
        for sp in ("left", "bottom"):
            ax.spines[sp].set_color(GRID)
        ax.tick_params(colors=MUTED, labelsize=8)
        ax.grid(True, color=GRID, lw=0.6, alpha=0.6)
        title = spec.label + (f" by {res['breakdown']}" if res["breakdown"] else "")
        ax.set_title(title, loc="left", fontsize=10, color=FG, fontweight="bold")

        if res["breakdown"]:
            for i, (label, pts) in enumerate(res["series"]):
                cur = [(t, v) for t, v in pts if t >= start]
                if cur:
                    ax.plot([t for t, _ in cur], [v for _, v in cur], lw=1.8,
                            color=PALETTE[i % len(PALETTE)], label=label or "?")
            if ax.get_legend_handles_labels()[0]:
                ax.legend(fontsize=7, facecolor=BG, edgecolor=GRID, labelcolor=FG, loc="best", ncol=2)
        else:
            pts = res["series"][0][1]
            cur = [(t, v) for t, v in pts if t >= start]
            prev = [(t + shift, v) for t, v in pts if res["prev_start"] <= t < start] if res["has_prev"] else []
            if prev:
                ax.plot([t for t, _ in prev], [v for _, v in prev], color=MUTED, lw=1.2, ls="--")
            xs, ys = [t for t, _ in cur], [v for _, v in cur]
            ax.plot(xs, ys, color=ACCENT, lw=2, marker="o" if len(xs) <= 16 else None, ms=3.5)
            ax.fill_between(xs, ys, alpha=0.15, color=ACCENT)

        ax.yaxis.set_major_formatter(FuncFormatter(lambda v, _p, pc=spec.pct: _fmt(v, pc)))
        loc = mdates.AutoDateLocator(minticks=3, maxticks=6)
        ax.xaxis.set_major_locator(loc)
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%b %d" if res["days"] <= 400 else "%b %Y"))

    fig.tight_layout(pad=1.4)
    buf = BytesIO()
    fig.savefig(buf, format="png", facecolor=BG)
    plt.close(fig)
    return buf.getvalue()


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
    name, icon = f"Universe {uid}", None
    try:
        d = await _get_json(session, "https://games.roblox.com/v1/games", universeIds=uid)
        name = d["data"][0]["name"]
    except Exception:
        pass
    try:
        d = await _get_json(session, "https://thumbnails.roblox.com/v1/games/icons",
                            universeIds=uid, size="150x150", format="Png")
        icon = d["data"][0]["imageUrl"]
    except Exception:
        pass
    return name, icon


def _end_time() -> datetime:
    today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    return today + timedelta(days=1) if INCLUDE_TODAY else today


# ----------------------------------------------------------------- commands
@app_commands.command(name="analytics", description="Analytics graphs for a Roblox experience you can view")
@app_commands.describe(
    link="Roblox game link (a Creator Dashboard link or universe ID also works)",
    days=f"How many days to show (default {DEFAULT_DAYS}); compared with the previous period of the same length",
    group="Which set of graphs (default: overview)",
    metric="One specific metric instead of a group (start typing to search)",
    breakdown="Split that metric by something, e.g. Platform or Country (uses overview's DAU if no metric)",
    granularity="Bucket size (default daily; not every metric supports weekly/monthly)",
    public="Post it in the channel for everyone (default: only you see it)",
)
@app_commands.choices(
    group=[app_commands.Choice(name=v[0], value=k) for k, v in GROUPS.items()] +
          [app_commands.Choice(name="Everything", value="all")],
    breakdown=[app_commands.Choice(name=b, value=b) for b in BREAKDOWNS],
    granularity=[app_commands.Choice(name=k, value=v) for k, v in GRANULARITIES.items()],
)
async def analytics(interaction: discord.Interaction, link: str,
                    days: app_commands.Range[int, 1, 1460] = DEFAULT_DAYS,
                    group: str = "overview", metric: str = "", breakdown: str = "",
                    granularity: str = "OneDay", public: bool = False):
    if not _allowed(interaction):
        await interaction.response.send_message("You're not allowed to use this command.", ephemeral=True)
        return
    key = _key()
    if not key:
        await interaction.response.send_message(f"`{KEY_ENV}` isn't set on the bot.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=not public)

    # what to query: [(group_key, group_title, [specs])]
    if breakdown and not metric:
        metric = "DailyActiveUsers"
    if metric:
        spec = CATALOG.get(metric) or S(metric, metric, "avg", grans=_DWM)
        plan = [("custom", "Custom", [spec])]
    elif group == "all":
        plan = [(k, v[0], v[1]) for k, v in GROUPS.items() if k != "overview"]
    else:
        plan = [(group, GROUPS[group][0], GROUPS[group][1])]

    end = _end_time()
    sem = asyncio.Semaphore(MAX_PARALLEL)
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as session:
            uid = await resolve_universe(session, link)
            (name, icon), _ = await asyncio.gather(
                game_info(session, uid),
                _probe(session, sem, key, uid, end),
            )
            flat = [(gk, spec) for gk, _t, specs in plan for spec in specs]
            outcomes = await asyncio.gather(*[
                fetch_metric(session, sem, key, uid, spec, days, granularity, end, breakdown)
                for _gk, spec in flat], return_exceptions=True)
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

    by_group = {gk: ([], []) for gk, _t, _s in plan}  # gk -> (results, skipped)
    for (gk, spec), out in zip(flat, outcomes):
        if isinstance(out, NoAccess):
            await interaction.followup.send("The API key lost access to that experience.", ephemeral=True)
            return
        if isinstance(out, Exception):
            by_group[gk][1].append(f"{spec.label}: {str(out)[:80]}")
        elif not out["series"]:
            by_group[gk][1].append(f"{spec.label}: no data")
        else:
            by_group[gk][0].append(out)

    last_day = end - timedelta(days=1)
    period = (f"Last **{days}d** ({(end - timedelta(days=days)):%d %b} - {last_day:%d %b}, UTC)"
              + ("" if breakdown else f" vs the previous {days}d (dashed)"))
    shown = 0
    for gk, title, _specs in plan:
        results, skipped = by_group[gk]
        if not results:
            if skipped:
                shown += 1
                await interaction.followup.send(
                    f"**{title}**: nothing to show.\n" + "\n".join(f"- {s}" for s in skipped[:10]),
                    ephemeral=not public)
            continue
        chunks = [results[i:i + CHARTS_PER_IMAGE] for i in range(0, len(results), CHARTS_PER_IMAGE)]
        for ci, chunk in enumerate(chunks):
            embed = discord.Embed(
                title=f"{name} · {title}" + (f" ({ci + 1}/{len(chunks)})" if len(chunks) > 1 else ""),
                description=period + "\n\n" + "\n".join(_line(r) for r in chunk),
                color=0x5865F2)
            if icon and shown == 0:
                embed.set_thumbnail(url=icon)
            if ci == len(chunks) - 1:
                notes = []
                if any(r["days"] < days for r in results):
                    notes.append("Some metrics keep less history, so they show a shorter window.")
                if skipped:
                    notes.append("Skipped: " + "; ".join(skipped)[:700])
                if notes:
                    embed.set_footer(text="\n".join(notes)[:2000])
            file = None
            try:
                png = await asyncio.to_thread(_render, chunk)
                file = discord.File(BytesIO(png), filename=f"{gk}_{ci}.png")
                embed.set_image(url=f"attachment://{gk}_{ci}.png")
            except ImportError:
                embed.add_field(name="Graphs unavailable", value="Add `matplotlib` to requirements.txt.")
            except Exception as e:
                print(f"[analytics] chart failed: {e!r}")
                embed.add_field(name="Graph failed", value=str(e)[:200])
            shown += 1
            kwargs = {"embed": embed, "ephemeral": not public}
            if file:
                kwargs["file"] = file
            try:
                await interaction.followup.send(**kwargs)
            except discord.HTTPException as e:
                print(f"[analytics] send failed: {e.status} {e.text}")
    if not shown:
        await interaction.followup.send("No data came back for that experience and range.", ephemeral=True)


async def _probe(session, sem, key, uid, end):
    """One tiny query first, so a key with no access fails fast instead of 60 times."""
    try:
        await _call(session, sem, key, uid, {"metric": "DailyActiveUsers", "granularity": "OneDay",
                                             "startTime": _iso(end - timedelta(days=2)), "endTime": _iso(end)})
    except NoAccess:
        raise
    except AnalyticsError:
        pass  # a data/metric problem, not an access one: the real queries will report it


@analytics.autocomplete("metric")
async def _metric_autocomplete(interaction: discord.Interaction, current: str):
    cur = current.lower()
    hits = [s for s in CATALOG.values() if cur in s.metric.lower() or cur in s.label.lower()]
    return [app_commands.Choice(name=f"{s.label} ({s.metric})"[:100], value=s.metric) for s in hits[:25]]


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


def register(bot):
    """Call once from main.py, before the bot starts (commands are synced in setup_hook)."""
    bot.tree.add_command(analytics)
    bot.tree.add_command(analyticstest)
    if not ALLOWED_USER_IDS:
        print("[analytics] ALLOWED_USER_IDS is empty, so nobody can use /analytics yet.")
    if not _key():
        print(f"[analytics] {KEY_ENV} is not set.")
