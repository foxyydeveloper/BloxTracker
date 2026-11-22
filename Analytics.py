"""
Analytics.py - /analytics: private Overview benchmarks for Roblox experiences you can view.

Logic only. All drawing lives in AnalyticsUI.py (needs Figtree.ttf next to it or in fonts/).

Uses Roblox's Open Cloud APIs (same API key for both):
  POST /analytics-query-api/v1/universes/{id}/metrics       your own numbers (daily series)
  POST /analytics-benchmark/v1/universes/{id}/benchmarks    the 50th/90th values + percentile curve the
                                                            Creator Hub compares you against

Setup
  1. Open Cloud API key with  universe-analytics > universe.analytics:read  (add every experience you want).
  2. Put the key in the ANALYTICS_KEY environment variable (never in the code).
  3. Put your Discord user ID(s) in ALLOWED_USER_IDS below.
  4. main.py: `from Analytics import register`, then `register(bot)` right after the bot is created.

/analytics link:<game link> [public:True]
  -> 2 merged images (each one image, Daily on top and 7 day below, split by a white/black/white neon border):
       1. Overview benchmarks   "Daily" (latest day) and "7 day average" (latest 7 days), each compared with the
                                period one week earlier.
       2. Snapshots             "Daily snapshot" and "7 day snapshot": Day 1 retention per acquisition source
                                (Total, Home Recommendation, Friends, Other, Search, Sponsored Ads).
     Set SINGLE_IMAGE = True below to get all four panels in one single image instead.
/retention link:<game link> [public:True]
  -> ONE image like the Creator Hub Retention page: Day 1, Day 7 and Day 30 retention cards stacked (average over the
     period + the daily line). The grey Benchmark band is only drawn when a benchmark series is passed in.
/analyticsdump link:<game link>
  -> debug table: the 7 day numbers under every weighting, so you can check them against the Creator Hub.
"""
import asyncio
import os
import re
from collections import Counter, namedtuple
from datetime import date, datetime, timedelta, timezone
from io import BytesIO
from statistics import NormalDist

import aiohttp
import discord
from discord import app_commands

from AnalyticsUI import (SERIES_ORDER, BenchmarkCard, RetentionCard, SnapSeries, SnapshotData, SnapTab, fmt_count,
                         fmt_minutes, fmt_percent, fmt_robux, merge_vertical, render_benchmarks, render_retention,
                         render_snapshot)
from utils import PLACE_RE, _get_json, _retry_after

# ----------------------------------------------------------------- config
ALLOWED_USER_IDS = [
    1546479900377223240,
    # 123456789012345678,   # <- your Discord user ID(s). Empty list = nobody can use the commands.
]
KEY_ENV = "ANALYTICS_KEY"
INCLUDE_TODAY = False         # False = stop at the last full UTC day (today's numbers are still partial)
# Days to step back from the newest day Roblox has when picking the Overview cards' day. 0 matches the Creator Hub
# once its page has refreshed (a Hub page loaded early in the UTC day can still show the day before: use 1 then).
CARD_LAG_DAYS = 0
# How the "Day 1 retention" snapshot header is averaged. The Hub's header (15.93%) is NOT the same number as its
# 7 day card (16.52%), so it is not the new-user weighting. Check /analyticsdump (D1 column) and pick the matching mode.
SNAP_D1_MODE = "plain"
SNAP_RANGE = 7                # the Hub's "Last 7 days" range: snapshot header numbers cover this many days
MAX_PARALLEL = 4              # queries running at once (keeps Roblox from rate limiting)
LOOKBACK_DAYS = 30            # history pulled per metric (retention lags up to ~8 days, plus 2 x 7 day windows)
BASE = "https://apis.roblox.com"
QUERY_URL = BASE + "/analytics-query-api/v1/universes/{uid}/metrics"
BENCH_URL = BASE + "/analytics-benchmark/v1/universes/{uid}/benchmarks"

# The two images: (key, label in the dropdown, days in the window, benchmark variant).
# "l7_average" asks Roblox for the 7 day rolling average benchmarks, which is what the Creator Hub's
# "7 day average" dropdown compares you against.
PERIODS = [("daily", "Daily", 1, None), ("7d", "7 day average", 7, "l7_average")]

SINGLE_IMAGE = False          # False = 2 merged images (Overview, Snapshots). True = all 4 panels in ONE image.

# Snapshots: Day 1 retention split by where the players came from. Roblox's name for that breakdown is tried in
# this order (the first one that returns data wins). Not sure about yours? /analyticstest metric:ForwardD1Retention
# breakdown:<name> prints the raw answer.
SOURCE_DIMENSIONS = ("AcquisitionSource", "Source", "TrafficSource")
# Retention page: 3 cards, the last 55 days of Day 1 / Day 7 / Day 30 retention (the metric names are Roblox's).
RETENTION_METRICS = (("Day 1 retention", "ForwardD1Retention"), ("Day 7 retention", "ForwardD7Retention"),
                     ("Day 30 retention", "ForwardD30Retention"))
RETENTION_DAYS = 72           # history pulled for the retention page (55 chart days + the lag of the slowest metric)
RETENTION_NEON = False        # True = every retention card as its own panel, split by the neon border
SNAP_POINTS = 6               # points drawn per line (the x axis shows 7 days, the 7th has no point yet)

# Percentiles requested from the benchmark API (max 10 per call). They draw the knob position; the 50th and
# 90th are the two tooltips.
BENCH_PERCENTILES = [5, 10, 20, 30, 40, 50, 60, 70, 80, 90]

# How a 7 day number is averaged from the daily values (this is what made some cards differ from the Hub):
#   "dau"    weight each day by its daily active users   (per-player metrics)
#   "new"    weight each day by its NEW users             (retention: the cohort that day, and play through rate)
#   "payers" weight each day by its paying users          (revenue per payer)
#   "plain"  simple mean of the daily values
# Not sure a card matches? Run /analyticsdump: it prints every option next to each other. Change it here.
WEIGHT_MODE = {
    "AveragePlayTimeMinutesPerDAU": "dau",
    "ForwardD1Retention":           "new",
    "ForwardD7Retention":           "new",
    "PayingUsersCVR":               "dau",
    "AverageRevenuePerPayingUser":  "payers",
    "RFYPlayThroughRate":           "new",
}

# Fallback only: used when the benchmark API gives nothing for a metric. Genre values copied by hand from the
# Creator Hub ("daily" / "7d" dropdown), as (50th, 90th[, percentile shown at exactly 0]).
STATIC_BENCHMARKS = {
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
        "daily": {},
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
#   metric = Open Cloud metric name   fmt = how the number is written   pct = a rate (0-1 values are scaled x100)
#   robux  = Robux icon before the number   suffix = what the Creator Hub appends to the title in 7 day mode
Spec = namedtuple("Spec", "title metric fmt pct robux suffix")
OVERVIEW = [
    Spec("Average playtime", "AveragePlayTimeMinutesPerDAU", fmt_minutes, False, False, "7 day average"),
    Spec("Day 1 retention", "ForwardD1Retention", fmt_percent, True, False, "7 day average"),
    Spec("Day 7 retention", "ForwardD7Retention", fmt_percent, True, False, "7 day average"),
    Spec("Payer conversion rate", "PayingUsersCVR", fmt_percent, True, False, "7 day average"),
    Spec("Average revenue per paying user", "AverageRevenuePerPayingUser", fmt_robux, False, True, "7 day average"),
    Spec("Play through rate", "RFYPlayThroughRate", fmt_percent, True, False, "7 day moving average"),
]
DAU, PAYERS, NEW_USERS = "DailyActiveUsers", "PayingUsers", "NewUsers"   # extra series used as weights

# Retention is only known a day or more after the fact, so those metrics end on their own last day.
LAGGING = {"ForwardD1Retention", "ForwardD7Retention"}
# Days with no payers can be missing from the API instead of 0, Creator Hub shows them as 0.
ZERO_IF_EMPTY = {"PayingUsersCVR", "AverageRevenuePerPayingUser", "ForwardD7Retention"}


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


def _err_msg(data: dict, status: int) -> str:
    err = data.get("error") if isinstance(data.get("error"), dict) else data
    return str(err.get("message") or f"HTTP {status}")


async def _once(session, method, url, headers, body=None):
    async with session.request(method, url, headers=headers, json=body) as r:
        try:
            data = await r.json(content_type=None)
        except Exception:
            data = {}
        return r.status, (data if isinstance(data, dict) else {}), _retry_after(r)


async def _post(session, url, key, body, tries=4):
    """POST with retries on 429 / 5xx. Returns (status, json)."""
    status, data = 0, {}
    for attempt in range(tries):
        status, data, wait = await _once(session, "POST", url, {"x-api-key": key}, body)
        if status == 429 and _err_code(data) != 3000 and attempt < tries - 1:
            await asyncio.sleep(min(wait, 10))
            continue
        if status in (500, 503, 504) and attempt < tries - 1:
            await asyncio.sleep(2 * (attempt + 1))
            continue
        break
    return status, data


async def _call(session, sem, key, uid, body) -> list:
    """One metrics query (handles retries, 429s and the 202 'poll me' flow). Returns response.values."""
    async with sem:
        status, data = await _post(session, QUERY_URL.format(uid=uid), key, body)
        if status in (401, 403):
            raise NoAccess("The key can't read this experience.")
        if status == 404:
            raise AnalyticsError("Roblox says that experience doesn't exist.")
        if status >= 400:
            code = _err_code(data)
            msg = "Too much data for one query." if (code == 3000 or status == 429) else _err_msg(data, status)
            raise MetricError(code, msg)

        for _ in range(25):  # long-running query: poll until it's done
            if data.get("done") or "response" in data or data.get("error"):
                break
            await asyncio.sleep(1.5)
            status, data, _w = await _once(session, "GET", f"{BASE}/analytics-query-api/{data.get('path', '')}",
                                           {"x-api-key": key})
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


def _points(data_points) -> list:
    """-> [(datetime, value), ...]; text-valued points are ignored."""
    pts = []
    for p in data_points or []:
        if p.get("stringValues") or p.get("value") is None or not p.get("time"):
            continue
        try:
            pts.append((_ts(p["time"]), float(p["value"])))
        except (ValueError, TypeError):
            continue
    pts.sort(key=lambda x: x[0])
    return pts


def _query_body(metric: str, end: datetime, days: int = None, **extra) -> dict:
    return {"metric": metric, "granularity": "OneDay", "startTime": _iso(end - timedelta(days=days or LOOKBACK_DAYS)),
            "endTime": _iso(end), **extra}


def _scale_rates(pts: list) -> list:
    """Roblox may send rates as 0-1; the Creator Hub shows percentages."""
    if pts and 0 < max(abs(v) for _, v in pts) <= 1.0:
        return [(t, v * 100) for t, v in pts]
    return pts


async def fetch_series(session, sem, key, uid, metric: str, pct: bool, end: datetime, days: int = None) -> list:
    """Daily points for one metric: [(datetime, value), ...] (rates shown as percentages)."""
    values = await _call(session, sem, key, uid, _query_body(metric, end, days))
    pts = _points(values[0].get("dataPoints")) if values else []
    return _scale_rates(pts) if pct else pts


TRUE_WORDS = {"true", "1", "yes", "y", "new", "newuser", "new user", "new users"}


async def fetch_new_users(session, sem, key, uid, end: datetime, days: int = None) -> list:
    """New users per day = daily active users where IsNewUser is true. Retention is a share of that day's cohort."""
    values = await _call(session, sem, key, uid, _query_body(DAU, end, days, breakdown=["IsNewUser"]))
    for series in values:
        for b in series.get("breakdowns") or []:
            if str(b.get("dimension", "")).lower() == "isnewuser" and str(b.get("value", "")).strip().lower() in TRUE_WORDS:
                return _points(series.get("dataPoints"))
    return []


# ----------------------------------------------------------------- numbers
def _dated(pts) -> dict:
    return {t.date(): v for t, v in pts or []}


def make_weights(series: dict, extra: dict) -> dict:
    """mode -> {date: weight}. A missing mode falls back to 'dau', then to a plain mean (None)."""
    dau = _dated(extra.get(DAU)) or None
    payers = _dated(extra.get(PAYERS)) or None
    if payers is None and dau:  # no PayingUsers series: daily active users x payer rate
        cvr = _dated(series.get("PayingUsersCVR"))
        payers = {d: n * cvr.get(d, 0.0) for d, n in dau.items()}
    return {"dau": dau, "new": _dated(extra.get(NEW_USERS)) or dau, "payers": payers or dau, "plain": None}


def _window(pts, end_day, days, zero_if_empty=False, weights=None):
    """Average over the `days` calendar days ending at end_day (UTC), each day counted by its weight."""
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


def _card_end(spec: Spec, ends: dict, lag: int = None):
    """Last day an Overview card uses: the newest day for that metric minus CARD_LAG_DAYS (like the Creator Hub)."""
    shared = max(ends.values()) if ends else None
    e = ends.get(spec.metric) or (shared if spec.metric in ZERO_IF_EMPTY else None)
    return e - timedelta(days=CARD_LAG_DAYS if lag is None else lag) if e else None


def _change(cur, prev):
    """% change. Creator Hub shows 0.0% when there's nothing to compare with, so that's what we return."""
    if cur is None:
        return None
    if prev is None or prev == 0:
        return 0.0
    return (cur - prev) / abs(prev) * 100


# ----------------------------------------------------------------- benchmarks
class Bench:
    """The genre / similar-player curve for one metric: [(percentile, value)] plus where it came from."""

    def __init__(self, points, kind=None, genre=None, zero_pct=0.0):
        self.points = sorted(points)
        self.kind, self.genre, self.zero_pct = kind, genre, zero_pct
        self.day = None            # the day Roblox's benchmark numbers are from (None for the static table)

    def at(self, pct):
        return next((v for p, v in self.points if p == pct), None)


_ND = NormalDist()


def percentile_of(v, bench: Bench):
    """Where `v` sits on the benchmark curve (0-100). Interpolates between the known percentiles in normal-score
    space (so 50th/90th alone still gives a sensible log-normal estimate) and extrapolates past the ends."""
    from math import log
    if v is None:
        return None
    if v <= 0:
        return float(bench.zero_pct)
    pts, top = [], 0.0
    for p, x in bench.points:           # positive values only, never decreasing
        if x > 0 and 0 < p < 100:
            top = max(top, x)
            pts.append((_ND.inv_cdf(p / 100), log(top)))
    if len(pts) < 2:
        return None
    lv = log(v)
    if lv <= pts[0][1] or lv >= pts[-1][1]:                  # tails: continue the slope of the last two points
        (z0, y0), (z1, y1) = (pts[0], pts[1]) if lv <= pts[0][1] else (pts[-1], pts[-2])
        if y1 == y0:
            z = z0
        else:
            z = z0 + (lv - y0) * (z1 - z0) / (y1 - y0)
    else:
        z = pts[-1][0]
        for (za, ya), (zb, yb) in zip(pts, pts[1:]):
            if ya <= lv <= yb:
                z = za if yb == ya else za + (lv - ya) / (yb - ya) * (zb - za)
                break
    return max(0.0, min(100.0, 100 * _ND.cdf(max(-8.0, min(8.0, z)))))


def _static_bench(genre, pkey, metric):
    row = ((STATIC_BENCHMARKS.get(genre) or {}).get(pkey) or {}).get(metric)
    if not row:
        return None
    return Bench([(50, row[0]), (90, row[1])], "static", genre, row[2] if len(row) > 2 else 0.0)


def _parse_benchmark(data: dict, spec: Spec, day) -> "Bench | None":
    """Benchmark response -> Bench for `day` (or the closest day Roblox has)."""
    by_day, info = {}, {}
    for series in (data.get("result") or {}).get("values") or []:
        dims = series.get("breakdownValue") or series.get("breakdownValues") or series.get("breakdowns") or []
        pct = next((b.get("value") for b in dims if str(b.get("dimension", "")).lower() == "percentile"), None)
        try:
            pct = float(pct)
        except (TypeError, ValueError):
            continue
        for p in series.get("dataPoints") or []:
            if p.get("value") is None or not p.get("time"):
                continue
            d = _ts(p["time"]).date()
            by_day.setdefault(d, {})[pct] = float(p["value"])
            md = p.get("metadata") or {}
            info[d] = (str(md.get("benchmarkType") or md.get("benchmark_type") or "").upper(), md.get("genre"))
    if not by_day:
        return None
    earlier = [d for d in by_day if d <= day]
    d = max(earlier) if earlier else min(by_day)    # newest day up to the card's day, else the closest later one
    vals = by_day[d]
    if spec.pct and vals and max(abs(x) for x in vals.values()) <= 1.0:     # same 0-1 rule as the series
        vals = {p: x * 100 for p, x in vals.items()}
    btype, genre = info.get(d, ("", None))
    kind = "similarity" if "SIMILAR" in btype else "genre" if "GENRE" in btype else "top" if "TOP" in btype else None
    bench = Bench(list(vals.items()), kind, genre)
    bench.day = d
    return bench


async def fetch_benchmark(session, sem, key, uid, spec: Spec, day, variant):
    body = {"metric": spec.metric, "startTime": _iso(datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
                                                     - timedelta(days=6)),
            "endTime": _iso(datetime(day.year, day.month, day.day, 23, 59, 59, tzinfo=timezone.utc)),
            "percentiles": BENCH_PERCENTILES}
    if variant:
        body["benchmarkVariantId"] = variant
    async with sem:
        status, data = await _post(session, BENCH_URL.format(uid=uid), key, body)
    if status in (401, 403):
        raise NoAccess("The key can't read benchmarks for this experience.")
    if status >= 400:
        raise AnalyticsError(f"{spec.title}: {_err_msg(data, status)[:90]}")
    return _parse_benchmark(data, spec, day)


async def load_benchmarks(session, sem, key, uid, series, genre):
    """-> ({period key: {metric: Bench}}, [problems]). Falls back to the hand-copied genre table per metric."""
    ends = _end_days(series)
    jobs = [(pkey, variant, spec, _card_end(spec, ends))
            for pkey, _l, _d, variant in PERIODS for spec in OVERVIEW if spec.metric in series]
    outs = await asyncio.gather(*[fetch_benchmark(session, sem, key, uid, spec, day, variant)
                                  for _p, variant, spec, day in jobs if day], return_exceptions=True)
    out, problems = {p[0]: {} for p in PERIODS}, []
    todo = iter(outs)
    for pkey, variant, spec, day in jobs:
        res = next(todo) if day else None
        if isinstance(res, NoAccess):
            problems.append(str(res))
            res = None
        elif isinstance(res, Exception):
            problems.append(str(res))
            res = None
        res = res or _static_bench(genre, pkey, spec.metric)
        if res:
            out[pkey][spec.metric] = res
    return out, sorted(set(problems))


def _basis(benches: dict, genre) -> str:
    """The text in the 'Benchmarks based on [...]' dropdown."""
    kinds = Counter((b.kind, b.genre) for per in benches.values() for b in per.values())
    (kind, bgenre), _n = kinds.most_common(1)[0] if kinds else (None, None)
    if kind in (None, "similarity"):
        return "experiences with similar players"
    if kind == "top":
        return "top experiences"
    g = bgenre or genre
    return "all experiences" if (g or "").lower() == "general" else f"{g} genre" if g else "genre"


# ----------------------------------------------------------------- cards
def build_cards(series: dict, benches: dict, days: int, weights: dict, weekly: bool = False) -> list:
    """One BenchmarkCard per overview metric: the latest `days` calendar days vs the same span a week earlier."""
    ends = _end_days(series)
    cards = []
    for spec in OVERVIEW:
        pts = series.get(spec.metric) or []
        zero = spec.metric in ZERO_IF_EMPTY
        end = _card_end(spec, ends)
        w = weights.get(WEIGHT_MODE.get(spec.metric, "dau"))
        c = _window(pts, end, days, zero, w) if end else None
        # Creator Hub compares with the same span one week earlier (0.0% when that week has no data).
        p = _window(pts, end - timedelta(days=7), days, zero, w) if end else None
        title = f"{spec.title} ({spec.suffix})" if weekly else spec.title
        card = BenchmarkCard(title, spec.fmt(c) if c is not None else "-", _change(c, p), robux=spec.robux)
        b = benches.get(spec.metric)
        if b and c is not None:
            card.percentile = percentile_of(c, b)
            p50, p90 = b.at(50), b.at(90)
            if p50 is not None and p90 is not None:
                card.p50, card.p90 = spec.fmt(p50), spec.fmt(p90)
                # The (i) icon shows up when the value is below the genre's 50th (never on revenue per payer).
                card.info = c < p50 and spec.metric != "AverageRevenuePerPayingUser"
        cards.append(card)
    return cards


# ----------------------------------------------------------------- snapshots
SOURCE_NAMES = {
    "homerecommendation": "Home Recommendation", "homerecommendations": "Home Recommendation",
    "recommendation": "Home Recommendation", "recommendations": "Home Recommendation",
    "friends": "Friends", "friend": "Friends",
    "other": "Other", "others": "Other",
    "search": "Search",
    "sponsoredads": "Sponsored Ads", "sponsored": "Sponsored Ads", "ads": "Sponsored Ads",
    "sponsoredad": "Sponsored Ads", "advertising": "Sponsored Ads",
}
D1 = "ForwardD1Retention"


def _source_name(raw: str) -> str:
    key = re.sub(r"[^a-z0-9]", "", raw.lower())
    if key in SOURCE_NAMES:
        return SOURCE_NAMES[key]
    return re.sub(r"(?<=[a-z])(?=[A-Z])|[_\-]+", " ", raw).strip().title()


async def fetch_sources(session, sem, key, uid, end: datetime):
    """Day 1 retention per acquisition source -> ({name: [(datetime, value)]}, problem or None)."""
    problem = "no data"
    for dim in SOURCE_DIMENSIONS:
        try:
            values = await _call(session, sem, key, uid, _query_body(D1, end, breakdown=[dim]))
        except NoAccess:
            raise
        except AnalyticsError as e:
            problem = f"{dim}: {str(e)[:70]}"
            continue
        out = {}
        for series in values:
            dims = series.get("breakdowns") or []
            raw = next((str(b.get("value")) for b in dims if str(b.get("dimension", "")).lower() == dim.lower()), None)
            if raw is None and len(dims) == 1:
                raw = str(dims[0].get("value"))
            pts = _points(series.get("dataPoints"))
            if raw and pts:
                out.setdefault(_source_name(raw), pts)
        if out:
            top = max(abs(v) for pts in out.values() for _t, v in pts)
            if 0 < top <= 1.0:     # same 0-1 -> percent rule as the other rates
                out = {n: [(t, v * 100) for t, v in pts] for n, pts in out.items()}
            return out, None
    return {}, problem


def _count(pts, end, days, weights=None):
    return _window(pts, end, days, False, weights)


def _snap_tab(label, pts, end, days, fmt, weights=None) -> SnapTab:
    if not pts or end is None:
        return SnapTab(label, "-", None)
    c = _count(pts, end, days, weights)
    p = _count(pts, end - timedelta(days=7), days, weights)
    return SnapTab(label, fmt(c) if c is not None else "-", _change(c, p))


def _snap_tab_line(label, pts, end, days, fmt) -> SnapTab:
    """Creator Hub header number = mean of the plotted line over the last SNAP_RANGE days (the daily line for the
    Daily snapshot, the rolling `days` average line for the 7 day one), compared with the 7 days before."""
    if not pts or end is None:
        return SnapTab(label, "-", None)

    def mean_line(e):
        vals = [v for v in (_window(pts, e - timedelta(days=i), days) for i in range(SNAP_RANGE)) if v is not None]
        return sum(vals) / len(vals) if vals else None

    c, p = mean_line(end), mean_line(end - timedelta(days=SNAP_RANGE))
    return SnapTab(label, fmt(c) if c is not None else "-", _change(c, p))


def build_snapshot(series: dict, extra: dict, sources: dict, weights: dict, days: int, title: str):
    """One SnapshotData: Day 1 retention per source over the last 6 days (daily values, or rolling 7 day averages)."""
    d1 = series.get(D1)
    ends = _end_days(series)
    end = ends.get(D1)
    if not d1 or end is None:
        return None
    ticks = [end - timedelta(days=SNAP_POINTS - 1 - i) for i in range(SNAP_POINTS + 1)]   # 6 days + the empty 7th
    shown = ticks[:SNAP_POINTS]
    wnew = weights.get("new")

    def total(d):
        if days == 1:
            return _dated(d1).get(d)
        return _window(d1, d, days, False, wnew)

    lines = [SnapSeries("Total", [total(d) for d in shown])]

    # Roblox leaves out days a source had nobody to measure; the Creator Hub plots those as 0.
    span = [end - timedelta(days=SNAP_POINTS + days - 2 - i) for i in range(SNAP_POINTS + days - 1)]
    for name, pts in sources.items():
        have = _dated(pts)
        if not any(d in have for d in span):
            continue
        filled = {d: have.get(d, 0.0) for d in span}
        if days == 1:
            vals = [filled.get(d) for d in shown]
        else:
            vals = []
            for d in shown:
                win = [filled[x] for x in (d - timedelta(days=k) for k in range(days)) if x in filled]
                vals.append(sum(win) / len(win) if win else None)
        lines.append(SnapSeries(name, vals))
    order = lambda s: (SERIES_ORDER.index(s.name) if s.name in SERIES_ORDER else len(SERIES_ORDER), s.name)
    lines.sort(key=order)

    shared = max((e for m, e in ends.items() if m not in LAGGING), default=None)

    def last_day(pts):
        return pts[-1][0].date() if pts else None

    # Hub: both snapshots say "Last 7 days", so the header is a 7 day figure in BOTH (never a single day).
    # Ratios (retention, playtime) are one weighted 7 day number, identical in both snapshots; the counts are the
    # mean of the plotted line (daily line / rolling 7 day line).
    tabs = [
        _snap_tab("Day 1 retention", d1, end, SNAP_RANGE, fmt_percent, weights.get(SNAP_D1_MODE)),
        _snap_tab_line("New users", extra.get(NEW_USERS), last_day(extra.get(NEW_USERS)), days, fmt_count),
        _snap_tab("Average playtime", series.get("AveragePlayTimeMinutesPerDAU"), shared, SNAP_RANGE, fmt_minutes,
                  weights.get(WEIGHT_MODE["AveragePlayTimeMinutesPerDAU"])),
        _snap_tab_line("Daily active users", extra.get(DAU), last_day(extra.get(DAU)), days, fmt_count),
    ]
    return SnapshotData(title, tabs, ticks, lines)


# ----------------------------------------------------------------- retention page
RET_POINTS = 55               # days drawn on the chart (the x axis has one more, still empty, slot)


def build_retention(series: dict, new_users: list) -> list:
    """3 RetentionCards. The chart ends on the newest Day 1 day; Day 7 / Day 30 end later by their own lag."""
    d1 = series.get("ForwardD1Retention")
    last = d1[-1][0].date() if d1 else max((p[-1][0].date() for p in series.values() if p), default=None)
    if last is None:
        return []
    start = last - timedelta(days=RET_POINTS - 1)
    weights = _dated(new_users) or None
    cards = []
    for title, metric in RETENTION_METRICS:
        pts = series.get(metric) or []
        have = _dated(pts)
        values = [have.get(start + timedelta(days=i)) for i in range(RET_POINTS)]
        end = pts[-1][0].date() if pts else None
        # Average over the period = every cohort's retention, weighted by how many new users that day had.
        avg = _window(pts, end, (end - start).days + 1, False, weights) if end and end >= start else None
        cards.append(RetentionCard(title, fmt_percent(avg) if avg is not None else "-", start, values))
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
    """One tiny query first, so a key with no access fails fast instead of 9 times."""
    try:
        await _call(session, sem, key, uid, {"metric": DAU, "granularity": "OneDay",
                                             "startTime": _iso(end - timedelta(days=2)), "endTime": _iso(end)})
    except NoAccess:
        raise
    except AnalyticsError:
        pass  # a data/metric problem, not an access one: the real queries will report it


async def collect(session, sem, key, uid, end):
    """All series for the overview + the weight series. -> (series, extra, skipped notes)."""
    jobs = {s.metric: fetch_series(session, sem, key, uid, s.metric, s.pct, end) for s in OVERVIEW}
    jobs[DAU] = fetch_series(session, sem, key, uid, DAU, False, end)
    jobs[PAYERS] = fetch_series(session, sem, key, uid, PAYERS, False, end)
    jobs[NEW_USERS] = fetch_new_users(session, sem, key, uid, end)
    outs = dict(zip(jobs, await asyncio.gather(*jobs.values(), return_exceptions=True)))
    for out in outs.values():
        if isinstance(out, NoAccess):
            raise out
    series, extra, skipped = {}, {}, []
    for spec in OVERVIEW:
        out = outs[spec.metric]
        if isinstance(out, Exception):
            skipped.append(f"{spec.title}: {str(out)[:80]}")
        elif not out:
            skipped.append(f"{spec.title}: no data")
        else:
            series[spec.metric] = out
    for name in (DAU, PAYERS, NEW_USERS):   # weights are optional: a miss just falls back to the next best
        extra[name] = outs[name] if isinstance(outs[name], list) else None
    return series, extra, skipped


def _buf(data: bytes):
    return BytesIO(data)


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
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=90)) as session:
            uid = await resolve_universe(session, link)
            (name, icon, genre), _ = await asyncio.gather(
                game_info(session, uid), _probe(session, sem, key, uid, end))
            series, extra, skipped = await collect(session, sem, key, uid, end)
            if not series:
                await interaction.followup.send("No data came back for that experience.\n" + "\n".join(skipped[:10]),
                                                ephemeral=True)
                return
            benches, bench_problems = await load_benchmarks(session, sem, key, uid, series, genre)
            try:
                sources, source_problem = await fetch_sources(session, sem, key, uid, end)
            except AnalyticsError as e:
                sources, source_problem = {}, str(e)[:80]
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

    weights = make_weights(series, extra)
    basis = _basis(benches, genre)
    overview, snapshots = [], []
    for pkey, label, days, _variant in PERIODS:
        cards = build_cards(series, benches.get(pkey, {}), days, weights, weekly=days > 1)
        try:
            overview.append(await asyncio.to_thread(render_benchmarks, cards, basis=basis, period=label))
        except Exception as e:
            print(f"[analytics] render failed: {e!r}")
            await interaction.followup.send(f"Couldn't draw the {label} image: {str(e)[:200]}", ephemeral=True)
            return
        snap = build_snapshot(series, extra, sources, weights, days,
                              "Daily snapshot" if days == 1 else f"{days} day snapshot")
        if snap:
            try:
                snapshots.append(await asyncio.to_thread(render_snapshot, snap))
            except Exception as e:
                print(f"[analytics] snapshot render failed: {e!r}")
                await interaction.followup.send(f"Couldn't draw the {label} snapshot: {str(e)[:200]}", ephemeral=True)
                return

    # Each group is ONE image: Daily on top, 7 day below, split by the white / black / white neon border.
    groups = [overview + snapshots] if SINGLE_IMAGE else [overview, snapshots]
    embeds, files = [], []
    for i, pngs in enumerate([g for g in groups if g]):
        merged = await asyncio.to_thread(merge_vertical, pngs)
        fname = f"analytics_{i + 1}.png"
        files.append(discord.File(fp=_buf(merged), filename=fname))
        embed = discord.Embed(color=0x5865F2)
        if i == 0:
            embed.title = f"{name} \u00b7 Overview"
            embed.description = f"**Universe ID:** ``{uid}``"
            if icon:
                embed.set_thumbnail(url=icon)
        embed.set_image(url=f"attachment://{fname}")
        embeds.append(embed)

    notes = []
    if not any(benches.values()):
        notes.append("No benchmarks available, so no percentile bars."
                     + (f" ({bench_problems[0]})" if bench_problems else ""))
    elif bench_problems:
        notes.append("Some benchmarks are missing: " + "; ".join(bench_problems[:3]))
    if not snapshots:
        notes.append("No Day 1 retention data, so no snapshots.")
    elif not sources:
        notes.append(f"Snapshots show Total only, no acquisition source breakdown ({source_problem}).")
    if skipped:
        notes.append("Skipped: " + "; ".join(skipped))
    if notes:
        embeds[-1].set_footer(text="\n".join(notes)[:2000])

    try:
        await interaction.followup.send(embeds=embeds, files=files, ephemeral=not public)
    except discord.HTTPException as e:
        print(f"[analytics] send failed: {e.status} {e.text}")
        await interaction.followup.send(f"Couldn't post the images (Discord error {e.status}).", ephemeral=True)


@app_commands.command(name="retention", description="Day 1 / Day 7 / Day 30 retention for a Roblox experience you can view")
@app_commands.describe(
    link="Roblox game link (a Creator Dashboard link or universe ID also works)",
    public="Post it in the channel for everyone (default: only you see it)",
)
async def retention(interaction: discord.Interaction, link: str, public: bool = False):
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
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=90)) as session:
            uid = await resolve_universe(session, link)
            (name, icon, _genre), _ = await asyncio.gather(
                game_info(session, uid), _probe(session, sem, key, uid, end))
            jobs = [fetch_series(session, sem, key, uid, m, True, end, RETENTION_DAYS) for _t, m in RETENTION_METRICS]
            jobs.append(fetch_new_users(session, sem, key, uid, end, RETENTION_DAYS))
            outs = await asyncio.gather(*jobs, return_exceptions=True)
    except NoAccess:
        await interaction.followup.send(
            "The API key can't read analytics for that experience.\n"
            "Open the key on the Creator Hub, add the experience under **Access Permissions**, "
            "enable `universe.analytics:read`, and save.", ephemeral=True)
        return
    except AnalyticsError as e:
        await interaction.followup.send(str(e), ephemeral=True)
        return
    except (aiohttp.ClientError, asyncio.TimeoutError):
        await interaction.followup.send("Couldn't reach Roblox right now, try again later.", ephemeral=True)
        return

    series, notes = {}, []
    for (title, metric), out in zip(RETENTION_METRICS, outs):
        if isinstance(out, NoAccess):
            await interaction.followup.send(str(out), ephemeral=True)
            return
        if isinstance(out, Exception):
            notes.append(f"{title}: {str(out)[:80]}")
        elif not out:
            notes.append(f"{title}: no data")
        else:
            series[metric] = out
    new_users = outs[-1] if isinstance(outs[-1], list) else []
    cards = build_retention(series, new_users)
    if not cards or not series:
        await interaction.followup.send("No retention data came back for that experience.\n" + "\n".join(notes[:5]),
                                        ephemeral=True)
        return
    if not new_users:
        notes.append("No new-user numbers, so the averages are plain (unweighted).")
    try:
        png = await asyncio.to_thread(render_retention, cards, neon=RETENTION_NEON)
    except Exception as e:
        print(f"[retention] render failed: {e!r}")
        await interaction.followup.send(f"Couldn't draw the retention page: {str(e)[:200]}", ephemeral=True)
        return
    embed = discord.Embed(title=f"{name} \u00b7 Retention", description=f"**Universe ID:** ``{uid}``", color=0x5865F2)
    if icon:
        embed.set_thumbnail(url=icon)
    embed.set_image(url="attachment://retention.png")
    if notes:
        embed.set_footer(text="\n".join(notes)[:2000])
    try:
        await interaction.followup.send(embed=embed, file=discord.File(fp=_buf(png), filename="retention.png"),
                                        ephemeral=not public)
    except discord.HTTPException as e:
        print(f"[retention] send failed: {e.status} {e.text}")
        await interaction.followup.send(f"Couldn't post the image (Discord error {e.status}).", ephemeral=True)


@app_commands.command(name="analyticstest", description="Debug: show the raw Roblox analytics response")
@app_commands.describe(link="Roblox game link, Creator Dashboard link or universe ID",
                       metric="Metric name (default DailyActiveUsers)", days="Days to ask for (default 7)",
                       breakdown="Optional breakdown dimension, e.g. AcquisitionSource (for the snapshot lines)")
async def analyticstest(interaction: discord.Interaction, link: str,
                        metric: str = "DailyActiveUsers", days: app_commands.Range[int, 1, 1460] = 7,
                        breakdown: str = ""):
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
    if breakdown.strip():
        body["breakdown"] = [breakdown.strip()]
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as session:
            uid = await resolve_universe(session, link)
            status, data, _w = await _once(session, "POST", QUERY_URL.format(uid=uid), {"x-api-key": key}, body)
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


@app_commands.command(name="analyticsdump", description="Debug: the 7 day numbers under every weighting + benchmarks")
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
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=90)) as session:
            uid = await resolve_universe(session, link)
            (_n, _i, genre), series_extra = await asyncio.gather(game_info(session, uid),
                                                                 collect(session, sem, key, uid, end))
            series, extra, _skipped = series_extra
            benches, problems = await load_benchmarks(session, sem, key, uid, series, genre)
    except AnalyticsError as e:
        await interaction.followup.send(str(e), ephemeral=True)
        return
    weights = make_weights(series, extra)
    ends = _end_days(series)
    names = ["Play", "D1", "D7", "Pay", "ARPPU", "PTR"]

    def row(label, mode, days=7, lag=0):
        cells = []
        for spec in OVERVIEW:
            e = _card_end(spec, ends, lag)
            v = _window(series.get(spec.metric) or [], e, days, spec.metric in ZERO_IF_EMPTY,
                        weights.get(mode) if mode else None) if e else None
            cells.append(f"{v:7.2f}" if v is not None else "      -")
        return f"{label:<9}" + "".join(cells)

    lines = [" " * 9 + "".join(f"{n:>7}" for n in names)]
    for lag in sorted({0, CARD_LAG_DAYS}):
        t = f"-{lag}d"
        lines += [row("1day" + t, "plain", 1, lag), row("plain" + t, "plain", 7, lag), row("dau" + t, "dau", 7, lag),
                  row("new" + t, "new", 7, lag), row("payers" + t, "payers", 7, lag)]
    lines.append(f"{'USED':<9}" + "".join(f"{WEIGHT_MODE[s.metric]:>7}" for s in OVERVIEW) + f"   lag={CARD_LAG_DAYS}")
    b7, b1 = benches.get("7d", {}), benches.get("daily", {})
    for tag, bd in (("p50/90 d", b1), ("p50/90 7", b7)):
        lines.append(f"{tag:<9}" + " ".join(f"{b.at(50):.4g}/{b.at(90):.4g}" if b and b.at(50) is not None else "-"
                                             for b in (bd.get(s.metric) for s in OVERVIEW)))
    lines.append("card day " + " ".join(f"{_card_end(s, ends):%m-%d}" for s in OVERVIEW if _card_end(s, ends)))
    lines.append("bench day " + " ".join(f"{b.day:%m-%d}" if b and b.day else "static" for b in
                                         (b1.get(s.metric) for s in OVERVIEW)))
    lines.append("curve   " + " ".join(f"{len(b.points)}" if b else "-" for b in (b1.get(s.metric) for s in OVERVIEW))
                 + " | " + " ".join(f"{len(b.points)}" if b else "-" for b in (b7.get(s.metric) for s in OVERVIEW))
                 + "  (points per benchmark: daily | 7d)")
    lines.append("kind   " + ",".join(sorted({str(b.kind) for b in b7.values()})) + f"  new_users={'ok' if extra.get(NEW_USERS) else 'MISSING'}")
    lines.append("newest " + " ".join(f"{ends[s.metric]:%m-%d}" for s in OVERVIEW if s.metric in ends))
    if problems:
        lines.append("bench: " + problems[0][:90])
    await interaction.followup.send(f"universe `{uid}`\n```\n" + "\n".join(lines)[:1850] + "\n```", ephemeral=True)


def register(bot):
    """Call once from main.py, before the bot starts (commands are synced in setup_hook)."""
    bot.tree.add_command(analytics)
    bot.tree.add_command(retention)
    bot.tree.add_command(analyticstest)
    bot.tree.add_command(analyticsdump)
    if not ALLOWED_USER_IDS:
        print("[analytics] ALLOWED_USER_IDS is empty, so nobody can use /analytics yet.")
    if not _key():
        print(f"[analytics] {KEY_ENV} is not set.")
