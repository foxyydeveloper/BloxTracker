"""
AnalyticsUI.py - everything visual for the analytics commands (Pillow + matplotlib).

This file never talks to Roblox or Discord: data goes in, PNG bytes come out.

Part 1 (this version): Overview Benchmarks
    render_benchmarks(cards, ...) -> bytes (PNG)
    A pixel-matched replica of the Creator Hub "Benchmarks based on ..." panel.

Needs Figtree.ttf (in a fonts/ folder or right next to this file, OFL licensed).
If it is missing the renderer falls back to Inter / DejaVu so it never crashes.

Preview:  python AnalyticsUI.py   ->  writes benchmarks_preview_daily.png / benchmarks_preview_7d.png
"""
from __future__ import annotations

import math
import os
from dataclasses import dataclass
from functools import lru_cache
from io import BytesIO
from typing import Optional, Sequence

from PIL import Image, ImageDraw, ImageFont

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


if __name__ == "__main__":
    for name, weekly in (("benchmarks_preview_daily.png", False), ("benchmarks_preview_7d.png", True)):
        with open(name, "wb") as fh:
            fh.write(render_benchmarks(demo_cards(weekly), period="7 day average" if weekly else "Daily"))
        print("wrote", name)
