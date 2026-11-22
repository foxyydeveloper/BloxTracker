"""
AnalyticsUI.py - everything visual for the analytics commands (Pillow + matplotlib).

This file never talks to Roblox or Discord: data goes in, PNG bytes come out.

Part 1: Overview Benchmarks
    render_benchmarks(cards, ...) -> bytes (PNG)
    A pixel-matched replica of the Creator Hub "Benchmarks based on ..." panel.

Part 2: Snapshots (Day 1 retention by acquisition source)
    render_snapshot(data, ...) -> bytes (PNG)
    A pixel-matched replica of the Creator Hub "Daily snapshot" panel (tabs, Date range box, smooth multi-line
    chart with markers, legend).

Merging
    merge_vertical([png, png, ...]) -> bytes (PNG)
    Stacks images top to bottom with a white / black / white neon divider between them.

Needs Figtree.ttf (in a fonts/ folder or right next to this file, OFL licensed).
If it is missing the renderer falls back to Inter / DejaVu so it never crashes.

Preview:  python AnalyticsUI.py   ->  writes overview_preview.png and snapshot_preview.png (each merged up/low)
"""
from __future__ import annotations

import math
import os
from dataclasses import dataclass, field
from datetime import date, timedelta
from functools import lru_cache
from io import BytesIO
from typing import Optional, Sequence

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

_DIR = os.path.dirname(os.path.abspath(__file__))
FONT_PATH = next((p for p in (os.path.join(_DIR, "fonts", "Figtree.ttf"), os.path.join(_DIR, "Figtree.ttf"))
                  if os.path.exists(p)), os.path.join(_DIR, "fonts", "Figtree.ttf"))

# ----------------------------------------------------------------- theme (Creator Hub dark)
BG = (18, 18, 20)
CARD_BORDER = (47, 47, 49)
TRACK = (82, 83, 88)            # unfilled part of the percentile bar
TOOLTIP = (38, 41, 46)
WHITE = (255, 255, 255)
TEXT = (218, 219, 223)          # titles / subtitle
TOOLTIP_TEXT = (216, 218, 224)
GREEN = (76, 193, 122)
LIGHT_GREEN = (118, 197, 105)
YELLOW = (225, 181, 58)
RED = (232, 86, 80)
PILL_UP_BG = (23, 46, 40)
PILL_DOWN_BG = TOOLTIP
ICON_GRAY = (190, 191, 194)
PILL_BG = (40, 41, 45)          # "experiences with similar players" dropdown

# ----------------------------------------------------------------- layout (1080 px wide reference)
CANVAS_W = 1080
MARGIN_X = 35.5
GRID_W = 1009.0                 # 35.5 -> 1044.5
COL_GAP = 17.5
COLS = 3
CARD_W = (GRID_W - COL_GAP * (COLS - 1)) / COLS
CARD_H = 239.0
ROW_GAP = 18.0
CARDS_TOP = 89.0
BOTTOM_PAD = 30.0
CARD_R = 14.0
PAD = 22.5                      # card edge -> content
VALUE_PX = 22.8                 # big number
PILL_GAP = 8.0                  # big number -> delta pill
TT_LABEL_PX = 15.8              # tooltip "50th"
TT_VALUE_PX = 15.5              # tooltip value

SEG_GAP = 7.5                   # gap between the three bar segments
BAR_H = 10.0

SS = 2                          # supersampling on top of the output scale (anti-aliasing)


# ----------------------------------------------------------------- data model
@dataclass
class BenchmarkCard:
    title: str                          # "Average playtime"
    value: str                          # already formatted: "32.9 min", "10.56%", "665.1"
    delta: Optional[float] = None       # % change vs previous period (77.4, -68.5, 0.0) or None
    percentile: Optional[float] = None  # 0-100 position among the genre, None = no benchmark yet
    p50: str = ""                       # formatted 50th percentile value
    p90: str = ""                       # formatted 90th percentile value
    info: bool = False                  # draw the (i) icon top right
    robux: bool = False                 # draw the Robux icon before the value


# ----------------------------------------------------------------- value formatting helpers
def fmt_minutes(v: float) -> str:
    return f"{v:.1f} min"


def fmt_percent(v: float, digits: int = 2) -> str:
    """v is already a percentage (10.56 -> '10.56%')."""
    return f"{v:.{digits}f}%"


def fmt_robux(v: float) -> str:
    """Up to one decimal, no trailing .0 (Creator Hub shows 440, 194, 569.6, 202.7)."""
    s = f"{v:,.1f}"
    return s[:-2] if s.endswith(".0") else s


def fmt_count(v: float) -> str:
    """30734 -> '30,734' (users)."""
    return f"{v:,.0f}"


def ordinal(n: float) -> str:
    n = int(round(n))
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


# Creator Hub colors the filled bar with a continuous red -> amber -> yellow-green -> green ramp.
# Stops are (percentile, RGB) sampled from real Creator Hub screenshots; between stops it is linear.
# 0th is extrapolated (Creator Hub draws no fill there anyway).
_RAMP = [
    (0, (218, 80, 78)),
    (5, (210, 102, 68)),
    (15, (223, 143, 56)),
    (22, (225, 181, 59)),
    (26, (220, 198, 60)),
    (36, (188, 197, 76)),
    (47, (152, 196, 91)),
    (53, (137, 196, 97)),
    (57, (131, 196, 99)),
    (64, (119, 196, 105)),
    (67, (115, 196, 106)),
    (83, (87, 195, 119)),
    (91, (76, 194, 122)),
    (97, (61, 195, 124)),
    (100, (61, 195, 124)),
]


def percentile_color(p: float):
    """Bar color for a percentile (continuous gradient, matches the Creator Hub)."""
    p = max(0.0, min(100.0, p))
    for (p0, c0), (p1, c1) in zip(_RAMP, _RAMP[1:]):
        if p <= p1:
            t = (p - p0) / (p1 - p0) if p1 > p0 else 0.0
            return tuple(round(a + (b - a) * t) for a, b in zip(c0, c1))
    return _RAMP[-1][1]


# ----------------------------------------------------------------- fonts
_FALLBACKS = {
    False: ["/usr/share/fonts/opentype/inter/Inter-Regular.otf", "DejaVuSans.ttf"],
    True: ["/usr/share/fonts/opentype/inter/Inter-Bold.otf", "DejaVuSans-Bold.ttf"],
}


@lru_cache(maxsize=64)
def _font(weight: int, px: float) -> ImageFont.FreeTypeFont:
    """Figtree at a given weight (300-900) and pixel size."""
    try:
        f = ImageFont.truetype(FONT_PATH, px)
        f.set_variation_by_axes([weight])
        return f
    except Exception:
        pass
    for name in _FALLBACKS[weight >= 600]:
        try:
            return ImageFont.truetype(name, px)
        except Exception:
            continue
    return ImageFont.load_default()


# ----------------------------------------------------------------- drawing canvas (works in reference px)
class _Canvas:
    def __init__(self, w: float, h: float, k: float):
        self.k = k
        self.img = Image.new("RGB", (round(w * k), round(h * k)), BG)
        self.d = ImageDraw.Draw(self.img, "RGBA")

    # -- shapes
    def rrect(self, x0, y0, x1, y1, r, fill=None, outline=None, width=1.0):
        k = self.k
        self.d.rounded_rectangle(
            [x0 * k, y0 * k, x1 * k - 1, y1 * k - 1], radius=r * k, fill=fill, outline=outline,
            width=max(1, round(width * k)) if outline else 0)

    def circle(self, cx, cy, r, fill=None, outline=None, width=1.0):
        k = self.k
        self.d.ellipse([(cx - r) * k, (cy - r) * k, (cx + r) * k - 1, (cy + r) * k - 1], fill=fill,
                       outline=outline, width=max(1, round(width * k)) if outline else 0)

    def poly(self, pts, fill):
        self.d.polygon([(x * self.k, y * self.k) for x, y in pts], fill=fill)

    def line(self, pts, fill, width):
        k = self.k
        pp = [(x * k, y * k) for x, y in pts]
        w = max(1, round(width * k))
        self.d.line(pp, fill=fill, width=w, joint="curve")
        for x, y in (pp[0], pp[-1]):  # round caps
            self.d.ellipse([x - w / 2, y - w / 2, x + w / 2 - 1, y + w / 2 - 1], fill=fill)

    # -- text (x, y = baseline origin in reference px)
    def text(self, x, y, s, weight, size, fill, anchor="ls", tracking=0.0):
        font = _font(weight, size * self.k)
        if not tracking:
            self.d.text((x * self.k, y * self.k), s, font=font, fill=fill, anchor=anchor)
            return
        cx = x * self.k  # letter-spaced text (left aligned only)
        for ch in s:
            self.d.text((cx, y * self.k), ch, font=font, fill=fill, anchor="ls")
            cx += font.getlength(ch) + tracking * self.k

    def width(self, s, weight, size, tracking=0.0) -> float:
        return _font(weight, size * self.k).getlength(s) / self.k + tracking * max(0, len(s) - 1)


def _fit(c: "_Canvas", text: str, weight: int, size: float, max_w: float) -> str:
    """Creator Hub clips long card titles at a word boundary: "Payer conversion rate (7 day…"."""
    if c.width(text, weight, size) <= max_w:
        return text
    words = text.split(" ")
    while len(words) > 1:
        words.pop()
        if c.width(" ".join(words) + "\u2026", weight, size) <= max_w:
            break
    return " ".join(words) + "\u2026"


# ----------------------------------------------------------------- small pieces
def _rounded_polygon(cx, cy, R, rc, sides=6, rot=-90, steps=8):
    """A regular polygon with rounded corners (pointy-top hexagon by default)."""
    verts = [(cx + R * math.cos(math.radians(rot + i * 360 / sides)),
              cy + R * math.sin(math.radians(rot + i * 360 / sides))) for i in range(sides)]
    pts = []
    for i in range(sides):
        p0, p1, p2 = verts[i - 1], verts[i], verts[(i + 1) % sides]

        def toward(a, b, dist):
            dx, dy = b[0] - a[0], b[1] - a[1]
            ln = math.hypot(dx, dy)
            return a[0] + dx / ln * dist, a[1] + dy / ln * dist

        a = toward(p1, p0, rc)
        b = toward(p1, p2, rc)
        for s in range(steps + 1):  # quadratic bezier a -> p1 -> b
            t = s / steps
            pts.append(((1 - t) ** 2 * a[0] + 2 * (1 - t) * t * p1[0] + t * t * b[0],
                        (1 - t) ** 2 * a[1] + 2 * (1 - t) * t * p1[1] + t * t * b[1]))
    return pts


def _robux_icon(c: _Canvas, cx, cy):
    c.poly(_rounded_polygon(cx, cy, 10.6, 2.6), ICON_GRAY)
    c.poly(_rounded_polygon(cx, cy, 9.1, 2.0), BG)
    c.poly(_rounded_polygon(cx, cy, 7.6, 1.7), ICON_GRAY)
    c.rrect(cx - 3.0, cy - 3.0, cx + 3.0, cy + 3.0, 1.0, fill=BG)
    c.rrect(cx - 1.3, cy - 1.3, cx + 1.3, cy + 1.3, 0.4, fill=ICON_GRAY)


def _info_icon(c: _Canvas, cx, cy):
    c.circle(cx, cy, 9.0, outline=WHITE, width=1.8)
    c.circle(cx, cy - 3.7, 1.2, fill=WHITE)
    c.rrect(cx - 0.95, cy - 1.3, cx + 0.95, cy + 4.6, 0.9, fill=WHITE)


def _arrow(c: _Canvas, cx, cy, up: bool, color):
    h, head, half = 10.6, 3.5, 3.3
    top, bot = cy - h / 2, cy + h / 2
    c.line([(cx, top), (cx, bot)], color, 1.35)
    if up:
        c.line([(cx - half, top + head), (cx, top), (cx + half, top + head)], color, 1.35)
    else:
        c.line([(cx - half, bot - head), (cx, bot), (cx + half, bot - head)], color, 1.35)


def _delta_pill(c: _Canvas, x, cy, delta: float) -> float:
    up = delta > 0
    s = f"{abs(delta):,.1f}%"
    tw = c.width(s, 400, 14.7)
    w, h = 21.8 + tw + 7.2, 22.0
    color = GREEN if up else TEXT
    c.rrect(x, cy - h / 2, x + w, cy + h / 2, 4.5, fill=PILL_UP_BG if up else PILL_DOWN_BG)
    _arrow(c, x + 9.7, cy, up, color)
    c.text(x + 20.4, cy + 5.6, s, 400, 14.7, color)
    return w


def _bar(c: _Canvas, x0, cy, width, pct: Optional[float]):
    """Three rounded segments (0-50th, 50th-90th, 90th-100th) with the filled part up to the knob."""
    k = c.k
    segs = [(0, .5 * width - SEG_GAP / 2),
            (.5 * width + SEG_GAP / 2, .9 * width - SEG_GAP / 2),
            (.9 * width + SEG_GAP / 2, width)]
    bw, bh = round(width * k), round(BAR_H * k)
    track = Image.new("L", (bw, bh), 0)
    td = ImageDraw.Draw(track)
    for a, b in segs:
        td.rounded_rectangle([a * k, 0, b * k - 1, bh - 1], radius=bh / 2, fill=255)
    ox, oy = round(x0 * k), round((cy - BAR_H / 2) * k)
    c.img.paste(TRACK, (ox, oy), track)
    if pct is None:
        return
    fill = track.copy()
    ImageDraw.Draw(fill).rectangle([width * pct / 100 * k, 0, bw, bh], fill=0)
    c.img.paste(percentile_color(pct), (ox, oy), fill)


def _knob(c: _Canvas, cx, cy):
    c.circle(cx, cy, 12.6, fill=(255, 255, 255, 26))   # soft halo
    c.circle(cx, cy, 9.3, fill=WHITE)
    c.circle(cx, cy, 7.5, fill=(188, 189, 191))


def _tooltip(c: _Canvas, cx, top, label: str, value: str, left_limit, right_limit):
    w = max(c.width(label, 700, TT_LABEL_PX), c.width(value, 700, TT_VALUE_PX)) + 18.0
    h = 47.0
    x0 = min(max(cx - w / 2, left_limit), right_limit - w)
    c.rrect(x0, top, x0 + w, top + h, 7.0, fill=TOOLTIP)
    c.poly([(cx - 6.8, top + 0.4), (cx - 1.4, top - 5.4), (cx + 1.4, top - 5.4), (cx + 6.8, top + 0.4)], TOOLTIP)
    mid = x0 + w / 2
    c.text(mid, top + 19.0, label, 700, TT_LABEL_PX, TOOLTIP_TEXT, "ms")
    c.text(mid, top + 38.0, value, 700, TT_VALUE_PX, TOOLTIP_TEXT, "ms")


# ----------------------------------------------------------------- one card
def _draw_card(c: _Canvas, card: BenchmarkCard, x, y):
    c.rrect(x, y, x + CARD_W, y + CARD_H, CARD_R, fill=BG, outline=CARD_BORDER, width=1.0)
    ix = x + PAD
    inner_w = CARD_W - 2 * PAD

    c.text(ix, y + 39.5, _fit(c, card.title, 650, 15.9, inner_w - (30.0 if card.info else 0.0)), 650, 15.9, TEXT)
    if card.info:
        _info_icon(c, x + CARD_W - 33.5, y + 33.5)

    vx = ix
    if card.robux:
        _robux_icon(c, ix + 11.0, y + 60.5)
        vx = ix + 26.5
    c.text(vx, y + 68.0, card.value, 700, VALUE_PX, WHITE)
    if card.delta is not None:
        _delta_pill(c, vx + c.width(card.value, 700, VALUE_PX) + PILL_GAP, y + 60.0, card.delta)

    bar_cy = y + 135.5
    _bar(c, ix, bar_cy, inner_w, card.percentile)
    if card.percentile is not None:
        p = max(0.0, min(100.0, card.percentile))
        kx = ix + inner_w * p / 100
        lab = ordinal(min(99, max(0, card.percentile)))  # Creator Hub does show "0th", never "100th"
        half = c.width(lab, 700, 15.6) / 2
        lx = min(max(kx, x + 10 + half), x + CARD_W - 10 - half)  # keep the label inside the card
        c.text(lx, y + 115.0, lab, 700, 15.6, WHITE, "ms")
        _knob(c, kx, bar_cy)
    if card.p50 or card.p90:
        lo, hi = x + 8, x + CARD_W - 8
        if card.p50:
            _tooltip(c, ix + inner_w * 0.5, y + 164.0, "50th", card.p50, lo, hi)
        if card.p90:
            _tooltip(c, ix + inner_w * 0.9, y + 164.0, "90th", card.p90, lo, hi)


# ----------------------------------------------------------------- header
def _chevron(c: _Canvas, cx, cy):
    c.line([(cx - 5.5, cy - 2.7), (cx, cy + 2.8), (cx + 5.5, cy - 2.7)], WHITE, 1.7)


def _draw_header(c: _Canvas, basis: str, subtitle_link: str, period: str):
    # "Benchmarks based on  [experiences with similar players v]"
    c.text(MARGIN_X + 0.2, 29.0, "Benchmarks based on", 700, 22.7, WHITE)
    px = MARGIN_X + c.width("Benchmarks based on", 700, 22.7) + 10.0
    pw = 14.0 + c.width(basis, 400, 15.6) + 16.0 + 11.0 + 20.0
    c.rrect(px, 5.0, px + pw, 40.0, 17.5, fill=PILL_BG)
    c.text(px + 14.0, 27.6, basis, 400, 15.6, TEXT)
    _chevron(c, px + pw - 22.0, 22.5)
    # "For home recommendation signals, visit Acquisition."
    lead = "For home recommendation signals, visit"
    c.text(MARGIN_X - 0.2, 61.5, lead, 400, 15.6, TEXT)
    ax = MARGIN_X - 0.2 + c.width(lead + " ", 400, 15.6)
    trk = max(0.0, (84.5 - c.width(subtitle_link, 700, 15.8)) / max(1, len(subtitle_link) - 1))
    c.text(ax, 61.5, subtitle_link, 700, 15.8, TEXT, tracking=trk)
    aw = c.width(subtitle_link, 700, 15.8, trk)
    c.rrect(ax, 65.8, ax + aw, 67.4, 0.4, fill=TEXT)
    c.text(ax + aw + 1.0, 61.5, ".", 400, 15.6, TEXT)
    # period dropdown, right aligned ("Daily v" / "7 day average v")
    cx = MARGIN_X + GRID_W - 22.0
    _chevron(c, cx, 48.4)
    c.text(cx - 17.6, 53.6, period, 700, 15.3, WHITE, "rs")


# ----------------------------------------------------------------- public API
def render_benchmarks(cards: Sequence[BenchmarkCard], *, basis: str = "experiences with similar players",
                      period: str = "Daily", subtitle_link: str = "Acquisition", scale: int = 2) -> bytes:
    """PNG bytes of the benchmarks panel. scale=2 gives a crisp 2160 px wide image."""
    cards = list(cards)[:COLS * 3]
    rows = max(1, -(-len(cards) // COLS))
    height = CARDS_TOP + rows * CARD_H + (rows - 1) * ROW_GAP + BOTTOM_PAD
    c = _Canvas(CANVAS_W, height, scale * SS)
    _draw_header(c, basis, subtitle_link, period)
    for i, card in enumerate(cards):
        r, col = divmod(i, COLS)
        _draw_card(c, card, MARGIN_X + col * (CARD_W + COL_GAP), CARDS_TOP + r * (CARD_H + ROW_GAP))
    out = c.img.resize((CANVAS_W * scale, round(height * scale)), Image.LANCZOS)
    buf = BytesIO()
    out.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def demo_cards(weekly: bool = False) -> list:
    """The six cards from a real Creator Hub screenshot (Daily, or 7 day average with weekly=True)."""
    if weekly:
        sfx = " (7 day average)"
        return [
            BenchmarkCard("Average playtime" + sfx, "60.9 min", 9.0, 80, "34.1 min", "69.0 min"),
            BenchmarkCard("Day 1 retention" + sfx, "17.07%", -8.6, 72, "11.81%", "19.99%"),
            BenchmarkCard("Day 7 retention" + sfx, "4.90%", -20.5, 78, "2.41%", "6.77%"),
            BenchmarkCard("Payer conversion rate" + sfx, "0.64%", -22.2, 26, "1.23%", "2.55%", info=True),
            BenchmarkCard("Average revenue per paying user" + sfx, "569.6", -5.6, 90, "202.7", "563.5", robux=True),
            BenchmarkCard("Play through rate (7 day moving average)", "0.47%", -44.7, 7, "0.83%", "1.47%", info=True),
        ]
    return [
        BenchmarkCard("Average playtime", "49.7 min", -7.2, 78, "33.1 min", "72.6 min"),
        BenchmarkCard("Day 1 retention", "17.85%", -4.4, 82, "12.51%", "19.83%"),
        BenchmarkCard("Day 7 retention", "4.05%", -30.4, 70, "2.57%", "6.69%"),
        BenchmarkCard("Payer conversion rate", "0.48%", -31.5, 22, "1.01%", "2.40%", info=True),
        BenchmarkCard("Average revenue per paying user", "440", -24.9, 82, "194", "566", robux=True),
        BenchmarkCard("Play through rate", "0.52%", -14.8, 11, "0.81%", "1.23%", info=True),
    ]




# ================================================================= Part 2: Snapshots
# A replica of the Creator Hub "Daily snapshot" card. Like the reference screenshot it is cropped at the top
# (no top border), so it stacks cleanly under another image.
SNAP_W, SNAP_H = 1080, 559
SNAP_BORDER = (33, 33, 35)
SNAP_CARD_X0, SNAP_CARD_X1, SNAP_CARD_R = 35.1, 1043.9, 20.0
BTN_BG = (42, 42, 50)
FIELD_BORDER = (37, 37, 39)
GRID_COLOR = (54, 54, 56)
AXIS_COLOR = (150, 150, 154)
INFO_BG = (26, 26, 32)
SNAP_PILL_UP = (26, 52, 43)
SNAP_PILL_DOWN = (34, 35, 40)
LABEL_GRAY = (194, 194, 196)

TITLE_PX, TAB_LABEL_PX, TAB_VALUE_PX, SNAP_PILL_PX = 22.2, 15.0, 25.9, 13.2
AXIS_Y_PX, AXIS_X_PX, LEGEND_PX = 13.9, 13.2, 12.5

TAB_X0, TAB_PAD, TAB_CLIP_X = 63.0, 18.0, 758.0
LINE_W, LINE_ALPHA = 1.9, 0.92
PLOT_X0, PLOT_DX, PLOT_TICKS = 105.0, 152.0, 7        # Nov 14 ... Nov 20 (the last day has no point yet)
PLOT_X1 = PLOT_X0 + PLOT_DX * (PLOT_TICKS - 1)
Y_BASE, Y_TOP = 456.85, 151.5                         # the 0 line and the top gridline

# name -> (color, marker). Unknown sources get the extra colors below.
SERIES_STYLE = {
    "Total":               ((60, 99, 254), "circle"),
    "Home Recommendation": ((59, 213, 127), "diamond"),
    "Friends":             ((223, 54, 255), "square"),
    "Other":               ((245, 213, 112), "triangle"),
    "Search":              ((1, 195, 230), "triangle_down"),
    "Sponsored Ads":       ((245, 88, 79), "circle"),
}
EXTRA_STYLES = [((255, 160, 60), "diamond"), ((170, 130, 255), "square"), ((120, 220, 220), "circle")]
SERIES_ORDER = list(SERIES_STYLE)


@dataclass
class SnapTab:
    label: str                          # "Day 1 retention"
    value: str                          # already formatted: "16.51%", "30,734"
    delta: Optional[float] = None       # % change vs the period before (None = no pill)


@dataclass
class SnapSeries:
    name: str                           # "Total", "Home Recommendation", ...
    values: list = field(default_factory=list)   # one number per day from days[0]; None = no data (gap)


@dataclass
class SnapshotData:
    title: str                          # "Daily snapshot"
    tabs: list                          # list[SnapTab]; the first one is the selected tab (underlined, charted)
    days: list                          # the 7 x axis days (date objects); points cover the first len(values)
    series: list                        # list[SnapSeries]
    date_range: str = "Last 7 days"


def _series_style(name: str, used: int):
    if name in SERIES_STYLE:
        return SERIES_STYLE[name]
    return EXTRA_STYLES[used % len(EXTRA_STYLES)]


# ----------------------------------------------------------------- chart maths
def _nice_axis(vmax: float):
    """-> (top, step): at most 5 intervals, step 1/2/2.5/5 x 10^n (20.66 -> 25 in steps of 5, like the Hub)."""
    if not vmax or vmax <= 0:
        return 5.0, 1.0
    for exp in range(-4, 8):
        for f in (1, 2, 2.5, 5):
            step = f * 10.0 ** exp
            n = math.floor(vmax / step + 1e-9) + 1        # always one tick above the data (100% -> 125%)
            if n <= 5:
                return step * n, step
    return vmax, vmax


def _monotone(points, steps: int = 28):
    """Smooth curve through the points that never overshoots (same idea as d3's curveMonotoneX)."""
    n = len(points)
    if n < 3:
        return list(points)
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    h = [xs[i + 1] - xs[i] for i in range(n - 1)]
    s = [(ys[i + 1] - ys[i]) / h[i] for i in range(n - 1)]
    sign = lambda v: (v > 0) - (v < 0)
    t = [0.0] * n
    for i in range(1, n - 1):
        p = (s[i - 1] * h[i] + s[i] * h[i - 1]) / (h[i - 1] + h[i])
        t[i] = (sign(s[i - 1]) + sign(s[i])) * min(abs(s[i - 1]), abs(s[i]), 0.5 * abs(p))
    t[0] = (3 * s[0] - t[1]) / 2
    t[-1] = (3 * s[-1] - t[-2]) / 2
    out = []
    for i in range(n - 1):
        for j in range(steps):
            u = j / steps
            h00, h10, h01, h11 = 2 * u ** 3 - 3 * u ** 2 + 1, u ** 3 - 2 * u ** 2 + u, -2 * u ** 3 + 3 * u ** 2, u ** 3 - u ** 2
            out.append((xs[i] + u * h[i], h00 * ys[i] + h10 * h[i] * t[i] + h01 * ys[i + 1] + h11 * h[i] * t[i + 1]))
    out.append(points[-1])
    return out


def _runs(pts):
    """Splits [(x, y|None)] into runs of consecutive real points (a gap breaks the line)."""
    run, runs = [], []
    for p in pts:
        if p[1] is None:
            if run:
                runs.append(run)
            run = []
        else:
            run.append(p)
    if run:
        runs.append(run)
    return runs


# ----------------------------------------------------------------- snapshot pieces
def _rect(c: _Canvas, x0, y0, x1, y1, fill):
    k = c.k
    ax0, ay0, ax1, ay1 = x0 * k, y0 * k, x1 * k - 1, y1 * k - 1
    if ax1 >= ax0 and ay1 >= ay0:
        c.d.rectangle([ax0, ay0, ax1, ay1], fill=fill)


def _marker(c: _Canvas, shape: str, cx, cy, color):
    if shape == "circle":
        c.circle(cx, cy, 4.5, fill=color)
    elif shape == "square":
        c.rrect(cx - 4.0, cy - 4.0, cx + 4.0, cy + 4.0, 0.4, fill=color)
    elif shape == "diamond":
        c.poly([(cx, cy - 5.1), (cx + 5.1, cy), (cx, cy + 5.1), (cx - 5.1, cy)], color)
    elif shape == "triangle":       # centred on its centroid, like the Hub's markers
        c.poly([(cx, cy - 5.1), (cx + 4.9, cy + 2.55), (cx - 4.9, cy + 2.55)], color)
    else:
        c.poly([(cx - 4.9, cy - 2.55), (cx + 4.9, cy - 2.55), (cx, cy + 5.1)], color)


def _snap_arrow(c: _Canvas, cx, cy, up: bool, color):
    h, head, half, w = 11.6, 3.4, 3.0, 1.15
    top, bot = cy - h / 2, cy + h / 2
    c.line([(cx, top), (cx, bot)], color, w)
    if up:
        c.line([(cx - half, top + head), (cx, top), (cx + half, top + head)], color, w)
    else:
        c.line([(cx - half, bot - head), (cx, bot), (cx + half, bot - head)], color, w)


def _snap_pill_width(c: _Canvas, delta: float) -> float:
    return 28.9 + c.width(f"{abs(delta):,.1f}%", 600, SNAP_PILL_PX) + 10.9


def _snap_pill(c: _Canvas, x, delta: float):
    up = delta > 0
    w = _snap_pill_width(c, delta)
    c.rrect(x, 90.8, x + w, 116.6, 6.0, fill=SNAP_PILL_UP if up else SNAP_PILL_DOWN)
    _snap_arrow(c, x + 15.2, 104.0, up, GREEN if up else WHITE)
    c.text(x + 28.9, 108.0, f"{abs(delta):,.1f}%", 600, SNAP_PILL_PX, WHITE)


def _draw_tabs(c: _Canvas, tabs):
    x = TAB_X0
    for i, tab in enumerate(tabs):
        vw = c.width(tab.value, 700, TAB_VALUE_PX)
        pw = _snap_pill_width(c, tab.delta) if tab.delta is not None else 0.0
        gw = vw + (10.3 + pw if tab.delta is not None else 0.0)
        lw = c.width(tab.label, 400, TAB_LABEL_PX)
        cw = max(gw, lw)
        cx = x + TAB_PAD + cw / 2
        c.text(cx, 79.4, tab.label, 450, TAB_LABEL_PX, TEXT, "ms")
        gx = cx - gw / 2
        c.text(gx, 112.0, tab.value, 700, TAB_VALUE_PX, WHITE)
        if tab.delta is not None:
            _snap_pill(c, gx + vw + 10.3, tab.delta)
        if i == 0:
            _rect(c, x, 124.6, x + cw + 2 * TAB_PAD, 126.4, WHITE)     # selected tab underline
        x += cw + 2 * TAB_PAD
        if x > TAB_CLIP_X:
            break
    # the Date range field sits on top of the tab row and hides whatever runs under it
    _rect(c, TAB_CLIP_X, 60, SNAP_W, 134, BG)


def _draw_header_controls(c: _Canvas, title: str, date_range: str):
    c.text(63.0, 39.5, title, 700, TITLE_PX, WHITE)
    # "View in Explore" + the three dots button
    c.rrect(862.0, 14.0, 973.2, 49.0, 9.0, fill=BTN_BG)
    c.text(917.6, 36.0, "View in Explore", 700, 13.05, WHITE, "ms")
    c.rrect(982.3, 14.0, 1017.6, 49.0, 9.0, fill=BTN_BG)
    for dy in (26.5, 31.5, 36.5):
        c.circle(999.7, dy, 1.65, fill=WHITE)


def _draw_date_range(c: _Canvas, text: str):
    c.rrect(775.0, 76.0, 1017.6, 123.6, 10.0, outline=FIELD_BORDER, width=1.0)
    _rect(c, 786.0, 74.0, 859.5, 78.5, BG)                           # notch in the border for the floating label
    c.text(791.0, 79.4, "Date range", 400, 13.3, LABEL_GRAY)
    c.text(791.0, 105.0, text, 400, 17.45, WHITE)
    c.poly([(995.0, 97.9), (1002.0, 97.9), (998.5, 102.2)], WHITE)


def _info_button(c: _Canvas):
    c.rrect(925.0, 150.4, 957.0, 181.8, 6.0, fill=INFO_BG)
    cx, cy = 941.5, 166.5
    c.circle(cx, cy, 9.6, outline=WHITE, width=1.5)
    c.circle(cx, cy - 4.6, 1.15, fill=WHITE)
    c.rrect(cx - 0.8, cy - 2.2, cx + 0.8, cy + 4.6, 0.3, fill=WHITE)
    c.rrect(cx - 2.2, cy - 2.2, cx + 0.8, cy - 1.3, 0.3, fill=WHITE)
    c.rrect(cx - 2.6, cy + 3.8, cx + 2.6, cy + 4.7, 0.3, fill=WHITE)


def _draw_chart(c: _Canvas, data: SnapshotData):
    vmax = max([v for s in data.series for v in s.values if v is not None] or [0.0])
    top, step = _nice_axis(vmax)
    yv = lambda v: Y_BASE - v * (Y_BASE - Y_TOP) / top
    xv = lambda i: PLOT_X0 + PLOT_DX * i

    # gridlines (dashed) + y labels
    n = int(round(top / step))
    for i in range(n + 1):
        v = i * step
        y = yv(v)
        if i > 0:
            x = PLOT_X0 - 0.6
            while x < PLOT_X1 - 0.5:
                _rect(c, x, y - 0.5, min(x + 3.0, PLOT_X1 - 0.5), y + 0.5, GRID_COLOR)
                x += 4.0
        c.text(87.7, y + 3.7, f"{v:g}%", 430, AXIS_Y_PX, TEXT, "rs")
    _rect(c, PLOT_X0 - 0.6, Y_BASE - 0.8, PLOT_X1 - 0.2, Y_BASE + 0.8, AXIS_COLOR)   # the 0 line

    # x labels ("Nov 14"); the last one is pushed back inside the plot like the Hub does
    for i, d in enumerate(data.days[:PLOT_TICKS]):
        lab = f"{d:%b} {d.day}"
        w = c.width(lab, 450, AXIS_X_PX)
        x0 = min(xv(i) - w / 2 - 0.5, PLOT_X1 + 0.5 - w)
        c.text(x0, 486.0, lab, 450, AXIS_X_PX, TEXT)

    _info_button(c)

    # lines + markers (later series are drawn on top)
    legend, styled, used = [], [], 0
    for s in data.series:
        color, shape = _series_style(s.name, used)
        used += s.name not in SERIES_STYLE
        styled.append((s, color, shape))
        legend.append((s.name, color, shape))
    for s, color, shape in reversed(styled):       # Total is on top, Sponsored Ads at the bottom (like the Hub)
        pts = [(xv(i), yv(v) if v is not None else None) for i, v in enumerate(s.values)]
        line_color = tuple(round(a * LINE_ALPHA + b * (1 - LINE_ALPHA)) for a, b in zip(color, BG))
        for run in _runs(pts):
            if len(run) > 1:
                c.line(_monotone(run), line_color, LINE_W)
        for x, y in pts:
            if y is not None:
                _marker(c, shape, x, y, color)

    # legend, centred on the card
    icon_w, icon_gap, item_gap = 18.0, 6.0, 22.0
    widths = [c.width(nm, 380, LEGEND_PX) for nm, _c, _s in legend]
    x = (SNAP_CARD_X0 + SNAP_CARD_X1) / 2 - (sum(icon_w + icon_gap + w for w in widths) + item_gap * (len(legend) - 1)) / 2
    for (nm, color, shape), w in zip(legend, widths):
        _rect(c, x, 520.5, x + icon_w, 522.5, color)
        _marker(c, shape, x + icon_w / 2, 521.5, color)
        c.text(x + icon_w + icon_gap, 525.0, nm, 380, LEGEND_PX, TEXT)
        x += icon_w + icon_gap + w + item_gap


def snapshot_image(data: SnapshotData, scale: int = 2) -> Image.Image:
    c = _Canvas(SNAP_W, SNAP_H, scale * SS)
    c.rrect(SNAP_CARD_X0, -80.0, SNAP_CARD_X1, SNAP_H + 10.0, SNAP_CARD_R, outline=SNAP_BORDER, width=1.0)
    _draw_header_controls(c, data.title, data.date_range)
    _draw_tabs(c, data.tabs)
    _draw_date_range(c, data.date_range)
    _draw_chart(c, data)
    return c.img.resize((SNAP_W * scale, SNAP_H * scale), Image.LANCZOS)


def render_snapshot(data: SnapshotData, *, scale: int = 2) -> bytes:
    """PNG bytes of one snapshot card (1080 x 559 reference px, x scale)."""
    return _png(snapshot_image(data, scale))


def _png(img: Image.Image) -> bytes:
    buf = BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


# ================================================================= merging (up / low) with a neon divider
SEP_H = 40.0                    # divider band height (reference px)
SEP_WHITE, SEP_BLACK = 3.0, 4.0  # stripe thickness: white / black / white
SEP_GLOW = 7.0                  # neon glow blur radius


def _separator(width: int, scale: int) -> Image.Image:
    """White / black / white neon divider on the panel background."""
    h = round(SEP_H * scale)
    band = Image.new("RGB", (width, h), BG)
    total = SEP_WHITE * 2 + SEP_BLACK
    y0 = (SEP_H - total) / 2
    x0, x1 = MARGIN_X * scale, (MARGIN_X + GRID_W) * scale
    stripes = [(y0, y0 + SEP_WHITE, 255), (y0 + SEP_WHITE, y0 + SEP_WHITE + SEP_BLACK, 0),
               (y0 + SEP_WHITE + SEP_BLACK, y0 + total, 255)]
    # glow comes from the two white stripes only, blurred twice (tight + wide) for a neon look
    mask = Image.new("L", (width, h), 0)
    md = ImageDraw.Draw(mask)
    for a, b, v in stripes:
        if v:
            md.rectangle([x0, a * scale, x1, b * scale - 1], fill=255)
    tight = mask.filter(ImageFilter.GaussianBlur(SEP_GLOW * scale * 0.35))
    wide = mask.filter(ImageFilter.GaussianBlur(SEP_GLOW * scale))
    glow = ImageChops.add(tight.point(lambda p: int(p * 0.75)), wide.point(lambda p: int(p * 0.9)))
    band.paste((255, 255, 255), (0, 0), glow)
    d = ImageDraw.Draw(band)
    for a, b, v in stripes:
        d.rectangle([x0, a * scale, x1, b * scale - 1], fill=(v, v, v))
    return band


def merge_vertical(pngs: Sequence[bytes], *, scale: int = 2) -> bytes:
    """Stacks PNGs top to bottom, each pair split by the white / black / white neon divider."""
    imgs = [Image.open(BytesIO(p)).convert("RGB") for p in pngs]
    if len(imgs) == 1:
        return pngs[0]
    width = max(i.width for i in imgs)
    sep = _separator(width, scale)
    height = sum(i.height for i in imgs) + sep.height * (len(imgs) - 1)
    out = Image.new("RGB", (width, height), BG)
    y = 0
    for n, im in enumerate(imgs):
        out.paste(im, ((width - im.width) // 2, y))
        y += im.height
        if n < len(imgs) - 1:
            out.paste(sep, (0, y))
            y += sep.height
    return _png(out)


# ================================================================= demo / preview
def demo_snapshot(weekly: bool = False) -> SnapshotData:
    """The numbers from the real Creator Hub screenshot (Day 1 retention by acquisition source)."""
    days = [date(2026, 11, 14 + i) for i in range(7)]
    vals = {
        "Total":               [17.68, 14.03, 15.51, 17.14, 17.64, 17.88],
        "Home Recommendation": [17.60, 14.77, 16.49, 18.21, 18.45, 19.35],
        "Friends":             [20.66, 14.44, 15.92, 16.41, 16.90, 17.55],
        "Other":               [17.31, 14.93, 16.00, 17.80, 17.80, 19.11],
        "Search":              [14.57, 11.99, 13.34, 14.69, 14.61, 10.76],
        "Sponsored Ads":       [7.65, 4.79, 5.85, 6.26, 0.0, 14.20],
    }
    tabs = [SnapTab("Day 1 retention", "16.51%", -11.7), SnapTab("New users", "30,734", -21.5),
            SnapTab("Average playtime", "60.9 min", 9.0), SnapTab("Daily active users", "60,343", 3.2)]
    return SnapshotData("7 day snapshot" if weekly else "Daily snapshot", tabs, days,
                        [SnapSeries(k, v) for k, v in vals.items()])




# ================================================================= Part 3: Retention page
# Three stacked cards (Day 1 / Day 7 / Day 30 retention), each with the average, a smooth daily line and the
# benchmark band. Like the reference screenshot the page starts 25 px above the first card and shows a sliver of
# the next card at the bottom.
RET_W = 1080
RET_CARD_X0, RET_CARD_X1, RET_CARD_R = 35.0, 1045.0, 16.0
RET_TOP, RET_PITCH, RET_H = 25.0, 615.0, 589.0       # first card's top border, card-to-card distance, card height
RET_BORDER = (30, 30, 35)
RET_GRID = (40, 40, 43)
RET_AXIS = (128, 128, 132)
RET_BAND = (37, 37, 40)
RET_SUB = (209, 211, 217)
RET_LEGEND_TEXT = (198, 198, 200)
RET_WHITE = (243, 243, 244)
NOTE_BOX = (39, 41, 48)
RET_X0, RET_DX, RET_SLOTS = 113.07, 16.4286, 56          # day slot 0 at x0; 56 slots, the last one is still empty
RET_X1 = 1016.5
RET_Y_TOP, RET_Y_BASE = 176.2, 481.5                      # 125% line / 0% line, relative to the card top
RET_LINE = (60, 99, 254)


@dataclass
class RetentionCard:
    title: str                                   # "Day 1 retention"
    average: str                                 # "17.28%"
    start: date                                  # the day of slot 0 (the chart starts one day before the first tick)
    values: list                                 # one number per day from `start`; None = no data (yet)
    bench_low: Optional[list] = None             # benchmark band, per day (None = no band, no legend entry)
    bench_high: Optional[list] = None
    notes: list = field(default_factory=list)    # day slots (floats) that carry an (i) box at the top of the chart
    subtitle: str = "Average over selected period"


def _info_glyph(c: _Canvas, cx, cy, color, r=9.6, stroke=1.5):
    c.circle(cx, cy, r, outline=color, width=stroke)
    c.circle(cx, cy - 4.6, 1.15, fill=color)
    c.rrect(cx - 0.8, cy - 2.2, cx + 0.8, cy + 4.6, 0.3, fill=color)
    c.rrect(cx - 2.2, cy - 2.2, cx + 0.8, cy - 1.3, 0.3, fill=color)
    c.rrect(cx - 2.6, cy + 3.8, cx + 2.6, cy + 4.7, 0.3, fill=color)


def _tilted_box(c: _Canvas, cx, cy, size=32.0, r=6.0, deg=-3.5, fill=NOTE_BOX):
    """The (i) box on the chart sits very slightly tilted in the Hub."""
    a, pts, h = math.radians(deg), [], size / 2
    for (ox, oy, start) in ((h - r, -h + r, -90), (h - r, h - r, 0), (-h + r, h - r, 90), (-h + r, -h + r, 180)):
        for s in range(0, 91, 15):
            t = math.radians(start + s)
            x, y = ox + r * math.cos(t), oy + r * math.sin(t)
            pts.append((cx + x * math.cos(a) - y * math.sin(a), cy + x * math.sin(a) + y * math.cos(a)))
    c.poly(pts, fill)


def _draw_retention_card(c: _Canvas, card: RetentionCard, T: float):
    c.rrect(RET_CARD_X0, T, RET_CARD_X1, T + RET_H, RET_CARD_R, outline=RET_BORDER, width=1.0)

    # header
    c.text(63.5, T + 58.2, card.title, 700, 22.1, RET_WHITE)
    tw = c.width(card.title, 700, 22.1)
    _info_glyph(c, 63.5 + tw + 25.0, T + 51.5, (213, 213, 215), 9.4, 1.4)
    c.rrect(862.0, T + 27.0, 973.2, T + 62.0, 9.0, fill=BTN_BG)
    c.text(917.6, T + 49.0, "View in Explore", 700, 13.05, WHITE, "ms")
    c.rrect(982.3, T + 27.0, 1017.6, T + 62.0, 9.0, fill=BTN_BG)
    for dy in (T + 39.5, T + 44.5, T + 49.5):
        c.circle(999.7, dy, 1.65, fill=WHITE)
    c.text(63.5, T + 104.3, card.subtitle, 400, 15.4, RET_SUB)
    c.text(63.5, T + 137.0, card.average, 700, 25.6, RET_WHITE)

    # axis
    ytop, ybase = T + RET_Y_TOP, T + RET_Y_BASE
    bh = card.bench_high or []
    vmax = max([v for v in card.values if v is not None] + [v for v in bh if v is not None] + [0.0])
    top, step = _nice_axis(vmax)
    yv = lambda v: ybase - v * (ybase - ytop) / top
    xv = lambda i: RET_X0 + RET_DX * i
    for i in range(int(round(top / step)) + 1):
        v, y = i * step, yv(i * step)
        if i > 0:
            x = RET_X0 - 0.6
            while x < RET_X1 - 0.5:
                _rect(c, x, y - 0.7, min(x + 3.0, RET_X1 - 0.5), y + 0.7, RET_GRID)
                x += 4.0
        c.text(95.7, y + 3.7, f"{v:g}%", 430, AXIS_Y_PX, TEXT, "rs")
    for i in range(1, RET_SLOTS, 7):
        d = card.start + timedelta(days=i)
        lab = f"{d:%b} {d.day}"
        c.text(xv(i) - c.width(lab, 450, AXIS_X_PX) / 2 - 0.5, T + 510.5, lab, 450, AXIS_X_PX, TEXT)

    # benchmark band, then the baseline and the line on top
    lo, hi = card.bench_low or [], card.bench_high or []
    if lo and hi:
        for run in _runs([(xv(i), (yv(h), yv(l)) if h is not None and l is not None else None)
                          for i, (l, h) in enumerate(zip(lo, hi))]):
            if len(run) > 1:
                up = _monotone([(x, y[0]) for x, y in run])
                dn = _monotone([(x, y[1]) for x, y in run])
                c.poly(up + dn[::-1], RET_BAND)
    _rect(c, RET_X0, ybase - 0.8, RET_X1, ybase + 0.8, RET_AXIS)
    line_color = tuple(round(a * LINE_ALPHA + b * (1 - LINE_ALPHA)) for a, b in zip(RET_LINE, BG))
    for run in _runs([(xv(i), yv(v) if v is not None else None) for i, v in enumerate(card.values)]):
        if len(run) > 1:
            c.line(_monotone(run), line_color, LINE_W)
    for n in card.notes:
        _tilted_box(c, xv(n), T + 190.5)
        c.circle(xv(n), T + 190.5, 9.6, outline=(247, 247, 248), width=1.5)
        _info_glyph(c, xv(n), T + 190.5, (247, 247, 248), 9.6, 1.5)

    # legend, centred on the card
    items = [("Total", RET_LINE, True)] + ([("Benchmark", RET_BAND, False)] if lo and hi else [])
    widths = [c.width(nm, 380, LEGEND_PX) for nm, _c, _l in items]
    x = (RET_CARD_X0 + RET_CARD_X1) / 2 - (sum(18 + 6 + w for w in widths) + 22 * (len(items) - 1)) / 2
    for (nm, color, is_line), w in zip(items, widths):
        if is_line:
            _rect(c, x, T + 545.5, x + 18, T + 547.5, color)
            c.circle(x + 9, T + 546.5, 4.5, fill=color)
        else:
            _rect(c, x, T + 545.0, x + 18, T + 550.0, color)
        c.text(x + 24, T + 550.0, nm, 380, LEGEND_PX, RET_LEGEND_TEXT)
        x += 24 + w + 22


def retention_image(cards, scale: int = 2, top: float = RET_TOP, bottom: float = 3.0, next_card: bool = True) -> Image.Image:
    """The cards stacked like the Creator Hub page (RET_PITCH apart)."""
    height = round(top + RET_PITCH * len(cards) + bottom)
    c = _Canvas(RET_W, height, scale * SS)
    for i, card in enumerate(cards):
        _draw_retention_card(c, card, top + RET_PITCH * i)
    if next_card:      # the top edge of the next card peeks in at the bottom, like the screenshot
        c.rrect(RET_CARD_X0, top + RET_PITCH * len(cards), RET_CARD_X1, top + RET_PITCH * len(cards) + RET_H, RET_CARD_R,
                outline=RET_BORDER, width=1.0)
    return c.img.resize((RET_W * scale, height * scale), Image.LANCZOS)


def render_retention(cards, *, scale: int = 2, neon: bool = False) -> bytes:
    """PNG of the retention page. neon=True renders every card on its own and stacks them with the neon divider."""
    if not neon:
        return _png(retention_image(cards, scale))
    parts = [_png(retention_image([cd], scale, top=25.0, bottom=24.0, next_card=False)) for cd in cards]
    return merge_vertical(parts, scale=scale)


def demo_retention() -> list:
    """The numbers from the real Creator Hub screenshot (Sep 27 - Nov 20)."""
    start = date(2026, 9, 27)
    names = [("Day 1 retention", "17.28%", [53.04]), ("Day 7 retention", "4.84%", [47.0, 51.5]),
             ("Day 30 retention", "3.93%", [24.0, 40.0])]
    out = []
    for k, (title, avg, notes) in zip("012", names):
        hi, lo = RET_DEMO["band"][k]
        out.append(RetentionCard(title, avg, start, RET_DEMO["total"][k], lo, hi, notes))
    return out


RET_DEMO = {'total': {'0': [None, None, None, None, None, None, 0, 100, 100, 100, 0, 0.0, 0.0, 0, 100, 0, 100, 0, 1.8, 57.9, 20.7, 25.4, 27.4, 17.8, 9.4, 8.8, 7.6, 10.0, 13.9, 9.8, 10.6, 11.5, 9.6, 6.8, 7.0, 10.6, 15.3, 17.4, 19.4, 19.4, 20.1, 21.7, 17.0, 18.8, 18.8, 18.0, 18.8, 19.2, 17.8, 14.3, 15.6, 17.2, 17.8, 18.0, 17.0], '1': [None, None, None, None, None, None, 0, 100, 100, 0, 0.0, 0.0, 0.0, 0.0, 0.0, 0, 100, 0, 0.0, 34.0, 4.5, 9.8, 8.6, 5.3, 4.1, 3.7, 3.7, 4.9, 4.9, 1.6, 2.5, 2.2, 2.5, 1.6, 2.7, 7.8, 6.5, 7.8, 7.6, 7.4, 6.1, 8.2, 8.0, 4.5, 4.3, 4.1, 3.7, 4.1, 4.7, None, None, None, None, None, None], '2': [None, None, None, None, None, None, 0, 100, 0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0, 100, 0, 100, 35.6, 4.9, 5.9, 4.5, 3.9, 3.5, 3.5, None, None, None, None, None, None, None, None, None, None, None, None, None, None, None, None, None, None, None, None, None, None, None, None, None, None, None, None, None]}, 'band': {'0': [[12.5, 14.5, 14.9, 15.3, 15.8, 15.8, 14.5, 14.5, 14.9, 15.3, 15.3, 17.8, 17.8, 17.0, 15.3, 15.3, 16.6, 16.6, 17.0, 17.0, 16.2, 15.8, 15.8, 16.2, 16.2, 16.2, 16.6, 16.6, 14.9, 14.9, 15.8, 15.8, 16.6, 16.6, 16.2, 14.1, 14.1, 16.2, 16.2, 16.6, 16.6, 16.6, 14.9, 14.9, 15.3, 15.8, 16.2, 15.8, 15.8, 14.5, 14.5, 16.2, 16.2, 17.0, 20.7], [7.2, 8.4, 8.8, 8.8, 8.8, 8.8, 8.2, 8.2, 8.4, 8.8, 9.2, 9.2, 9.6, 9.6, 8.4, 8.4, 9.2, 9.2, 9.6, 9.6, 8.8, 8.8, 8.8, 8.8, 9.6, 9.6, 9.6, 9.2, 10.4, 10.4, 11.2, 11.2, 10.4, 8.4, 8.4, 8.4, 8.4, 8.4, 8.4, 8.4, 8.4, 8.4, 8.0, 8.0, 8.0, 8.0, 8.4, 8.4, 7.6, 7.6, 7.6, 8.0, 8.0, 12.5, 17.4]], '1': [[4.3, 3.5, 3.5, 3.9, 3.9, 3.9, 4.3, 4.3, 3.9, 3.9, 3.9, 4.3, 4.3, 5.1, 5.1, 3.9, 3.9, 3.9, 3.9, 3.9, 4.3, 3.9, 3.9, 3.9, 3.1, 3.1, 3.1, 3.9, 3.9, 3.9, 1.4, 1.4, 1.4, 3.9, 4.1, 4.1, 3.9, 3.9, 3.9, 3.9, 4.3, 4.7, 4.7, 3.5, 3.5, 3.1, 3.1, 6.8], [1.8, 1.0, 1.0, 1.0, 1.0, 1.0, 0.4, 0.0, 0.0, 1.0, 1.0, 1.0, 1.4, 1.4, 1.4, 1.4, 0.4, 0.4, 0.4, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.8, 0.8, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 5.1]], '2': [[1.8, 1.8, 1.8, 1.8, 1.8, 1.8, 1.8, 1.8, 1.8, 1.8, 1.8, 1.8, 1.8, 1.8, 1.8, 1.8, 1.8, 2.0, 2.2, 2.2, 1.8, 1.8, 1.8, 1.8, 14.9], [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 4.3]]}}

if __name__ == "__main__":
    ov = [render_benchmarks(demo_cards(w), period="7 day average" if w else "Daily") for w in (False, True)]
    with open("overview_preview.png", "wb") as fh:
        fh.write(merge_vertical(ov))
    sn = [render_snapshot(demo_snapshot(w)) for w in (False, True)]
    with open("snapshot_preview.png", "wb") as fh:
        fh.write(merge_vertical(sn))
    with open("snapshot_single_preview.png", "wb") as fh:
        fh.write(sn[0])
    with open("retention_preview.png", "wb") as fh:
        fh.write(render_retention(demo_retention()))
    with open("retention_neon_preview.png", "wb") as fh:
        fh.write(render_retention(demo_retention(), neon=True))
    print("wrote overview_preview.png, snapshot_preview.png, retention_preview.png (+ neon variant)")
