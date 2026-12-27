"""Scout tickets: /submit-game, /remove-game, /transcript and /log, plus the transcript renderer.

Every submission opens a private ticket channel named after the game. Closing it (or /remove-game) saves a
transcript (a Discord-looking PDF drawn in memory with Pillow, nothing is hosted) to #scout-transcripts and DMs
it to the scout before the channel is deleted. Tickets go into the "tickets" category; when it is full (50
channels) a numbered one is made. A game with an open ticket can't be submitted again.
"""

import asyncio
import io
import os
import re
import time
import traceback
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import lru_cache
from io import BytesIO
from typing import Optional
from urllib.parse import urlparse

import aiohttp
import discord
from discord import app_commands
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

import database as db
from claims import EXECUTIVE_ROLE_ID, is_executive
from feeds import (
    ADMIN_ID, PLACE_RE, STAFF_ROLE_ID, THUMBNAILS, GameStatsError, GameView, admin_only, fetch_game_data, get_emoji,
    is_admin, scouts_only,
)

Image.MAX_IMAGE_PIXELS = 40_000_000  # refuse decompression bombs
LANCZOS = Image.Resampling.LANCZOS

# ------------------------------------------------------------------ config

TICKET_CATEGORY_NAME = "tickets"  # every category whose name contains this is a ticket category (new ones: "Tickets 2", ...)
MAX_CHANNELS_PER_CATEGORY = 50  # Discord's limit
TRANSCRIPT_CHANNEL_NAME = "scout-transcripts"  # found by name (or by ID below)
TRANSCRIPT_CHANNEL_ID = 0  # optional: force one specific channel
CLOSE_REASON = "Submission closed"
DEAL_LABELS = {
    "full_sale": "Selling full game",
    "revenue_share": "$[Y] for X%",
    "liveops": "LiveOPS Partnership",
    "open": "Open to all offers",
}

IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp")
MAX_LOG_IMAGES = 20
MAX_FILES_PER_MESSAGE = 10  # Discord's limit
SEPARATOR_WIDTH = 120  # neon divider between joined /log images
START_TIMEOUT, IDLE_TIMEOUT, TOTAL_COLLECT_SECONDS = 120, 60, 600  # /log: first upload, between uploads, hard cap (token dies at 15 min)
FINISH_WORDS = {"skip", "done"}
PROOF_TIMEOUT = 180  # /submit-game without an attached proof: how long to wait for the screenshot message


def safe_ext(filename: str, default: str = ".png") -> str:
    """Upload extension, only if it is a known image type (it ends up in attachment:// URLs)."""
    ext = os.path.splitext(filename or "")[1].lower()
    return ext if ext in IMAGE_EXTS else default


def is_image(att) -> bool:
    return (att.content_type or "").startswith("image/") or att.filename.lower().endswith(IMAGE_EXTS)


# ============================================================ TRANSCRIPT RENDERER
# Dark Discord look, drawn at 2x so it stays sharp when zoomed: server header, ticket summary, role colours,
# APP / STAFF tags, replies, full markdown, code blocks, embeds, image grids, stickers, reactions and buttons.
# Fonts: the first Inter / Roboto / Segoe UI / Arial / DejaVu / Liberation found is used. To force a look, put
# Inter-Regular.ttf and Inter-Bold.ttf in a "fonts" folder next to this file.

MAX_MESSAGES = 5000  # hard cap so a huge channel can't eat the bot's memory
MAX_IMAGES, MAX_EMOJIS = 250, 300  # downloads per transcript
CHAT_W, PDF_PAGE_HEIGHT, PDF_DPI = 860, 2000, 100
MEMBERS_W = 240
WIDTH = CHAT_W + MEMBERS_W
SS = 2  # supersampling: layout is in 1x units, pixels are drawn at SS times that
HEADER_H, PAD, AVATAR = 60, 16, 44
BODY_X = PAD + AVATAR + 12
BODY_W = CHAT_W - BODY_X - PAD
CARD_W = min(BODY_W, 600)
INVITE_RE = re.compile(r"(?:discord\.gg|discord(?:app)?\.com/invite)/([A-Za-z0-9-]{2,32})")
INVITE_API = "https://discord.com/api/v10/invites/{code}?with_counts=true"
IMG_MAX = (550, 350)
STACK_GAP = 5
GROUP_SECONDS = 7 * 60  # same author within this long = one group (no repeated name)
TWEMOJI = "https://cdn.jsdelivr.net/gh/jdecked/twemoji@15.1.0/assets/72x72/{code}.png"
CUSTOM_EMOJI = "https://cdn.discordapp.com/emojis/{id}.png?size=64"
ALLOWED_HOSTS = ("discordapp.com", "discordapp.net", "discord.com", "rbxcdn.com", "jsdelivr.net")  # a ticket message can't make the bot fetch anything else

# Discord's current dark theme
BG, HEAD_BG, CARD_BG, LINE = (26, 26, 30), (18, 18, 20), (36, 36, 41), (48, 48, 54)
TEXT, WHITE, MUTED, LINK = (220, 221, 225), (251, 251, 251), (148, 150, 160), (90, 169, 255)
MENTION_BG, MENTION_FG, CODE_BG, BLURPLE = (43, 46, 83), (189, 196, 255), (17, 17, 20), (88, 101, 242)
BUTTON_COLORS = {"primary": BLURPLE, "secondary": (54, 54, 60), "success": (0, 134, 58), "danger": (208, 44, 50), "link": (54, 54, 60)}
DIVIDER, DARKEST, GREEN, YELLOW = (72, 72, 80), (17, 17, 20), (35, 165, 90), (240, 178, 50)
PING_BG, BORDER = (46, 40, 30), (54, 54, 61)
AVATAR_COLORS = [BLURPLE, (87, 242, 135), (254, 231, 92), (235, 69, 158), (237, 66, 69)]

_FONT_FILES = {
    "regular": ["Inter-Regular.ttf", "Inter.ttf", "Roboto-Regular.ttf", "segoeui.ttf", "NotoSans-Regular.ttf", "Arial.ttf", "arial.ttf", "LiberationSans-Regular.ttf", "DejaVuSans.ttf", "Helvetica.ttc"],
    "bold": ["Inter-SemiBold.ttf", "Inter-Bold.ttf", "Roboto-Bold.ttf", "segoeuib.ttf", "NotoSans-Bold.ttf", "Arial Bold.ttf", "arialbd.ttf", "LiberationSans-Bold.ttf", "DejaVuSans-Bold.ttf"],
    "italic": ["Inter-Italic.ttf", "Roboto-Italic.ttf", "segoeuii.ttf", "NotoSans-Italic.ttf", "ariali.ttf", "LiberationSans-Italic.ttf", "DejaVuSans-Oblique.ttf"],
    "bolditalic": ["Inter-SemiBoldItalic.ttf", "Inter-BoldItalic.ttf", "Roboto-BoldItalic.ttf", "segoeuiz.ttf", "NotoSans-BoldItalic.ttf", "arialbi.ttf", "LiberationSans-BoldItalic.ttf", "DejaVuSans-BoldOblique.ttf"],
    "mono": ["JetBrainsMono-Regular.ttf", "DejaVuSansMono.ttf", "consola.ttf", "Menlo.ttc", "LiberationMono-Regular.ttf", "cour.ttf"],
}
_FONT_DIRS = [
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts"), "/usr/share/fonts", "/usr/local/share/fonts",
    "/Library/Fonts", "/System/Library/Fonts", os.path.expanduser("~/.fonts"), r"C:\Windows\Fonts",
]


@lru_cache(maxsize=1)
def _font_index() -> dict:
    index = {}
    for base in _FONT_DIRS:
        for root, _dirs, files in os.walk(base):
            for name in files:
                index.setdefault(name.lower(), os.path.join(root, name))
    return index


@lru_cache(maxsize=128)
def font(kind: str, size: int):
    index = _font_index()
    for name in _FONT_FILES[kind]:
        if path := index.get(name.lower()):
            try:
                return ImageFont.truetype(path, size)
            except OSError:
                continue
    return ImageFont.load_default(size)


def _allowed_url(url: str) -> bool:
    try:
        u = urlparse(url)
    except ValueError:
        return False
    host = (u.hostname or "").lower()
    return u.scheme == "https" and any(host == h or host.endswith("." + h) for h in ALLOWED_HOSTS)


# ---- text and emoji

MARK_L, MARK_R = "\x01", "\x02"  # wraps a resolved @mention / #channel so it is drawn as a chip
_EM = (
    "[\u203c\u2049\u2122\u2139\u2194-\u21aa\u231a-\u23ff\u24c2\u25aa-\u25fe\u2600-\u27bf\u2934\u2935"
    "\u2b05-\u2b55\u3030\u303d\u3297\u3299\U0001F000-\U0001FAFF]"
)
EMOJI_RE = re.compile(
    rf"(?:[\U0001F1E6-\U0001F1FF]{{2}}|{_EM}(?:\uFE0F|[\U0001F3FB-\U0001F3FF])?"
    rf"(?:\u200D{_EM}(?:\uFE0F|[\U0001F3FB-\U0001F3FF])?)*)"
)
TOKEN_RE = re.compile(
    r"""
    (?P<esc>\\(?P<esct>[*_~|`>\\]))
   |(?P<custom><a?:\w+:(?P<eid>\d+)>)
   |(?P<mark>\x01(?P<mtxt>[^\x02]*)\x02)
   |(?P<code>`(?P<ctxt>[^`\n]+)`)
   |(?P<link>\[(?P<ltxt>[^\]]+)\]\(<?https?://[^)\s]+\))
   |(?P<url><?https?://[^\s<>]+>?)
   |(?P<bi>\*\*\*(?P<bit>.+?)\*\*\*)
   |(?P<bold>\*\*(?P<btxt>.+?)\*\*(?!\*))
   |(?P<under>__(?P<utxt>.+?)__)
   |(?P<strike>~~(?P<stxt>.+?)~~)
   |(?P<spoil>\|\|(?P<sptxt>.+?)\|\|)
   |(?P<star>\*(?![\s*])(?P<itxt>[^*]+?)(?<!\s)\*)
   |(?P<lodash>(?<!\w)_(?!_)(?P<i2txt>.+?)_(?!\w))
   |(?P<every>@everyone|@here)
    """,
    re.X,
)
_WRAPPERS = (("bi", "bit", "bi"), ("bold", "btxt", "b"), ("under", "utxt", "u"), ("strike", "stxt", "s"),
             ("spoil", "sptxt", "p"), ("star", "itxt", "i"), ("lodash", "i2txt", "i"))


def twemoji_code(char: str) -> str:
    if "\u200d" not in char:
        char = char.replace("\ufe0f", "")
    return "-".join(f"{ord(c):x}" for c in char)


def _split_emoji(text: str, style: frozenset) -> list:
    out, pos = [], 0
    for m in EMOJI_RE.finditer(text):
        if m.start() > pos:
            out.append(("t", text[pos : m.start()], style))
        out.append(("emoji", twemoji_code(m.group(0)), style))
        pos = m.end()
    return out + ([("t", text[pos:], style)] if pos < len(text) else [])


def tokenize(line: str, style: frozenset = frozenset()) -> list:
    """One line of Discord markdown -> [(kind, value, style flags)]; nested styles are combined."""
    out, pos = [], 0
    for m in TOKEN_RE.finditer(line):
        if m.start() > pos:
            out += _split_emoji(line[pos : m.start()], style)
        pos = m.end()
        if m["esc"]:
            out.append(("t", m["esct"], style))
        elif m["custom"]:
            out.append(("emoji", "c" + m["eid"], style))
        elif m["mark"] is not None:
            out.append(("mention", m["mtxt"], style))
        elif m["code"]:
            out.append(("code", m["ctxt"], style))
        elif m["link"]:
            out.append(("t", m["ltxt"], style | {"l"}))
        elif m["url"]:
            out.append(("t", m["url"].strip("<>").rstrip(".,;:!?)"), style | {"l"}))
        elif m["every"]:
            out.append(("mention", m["every"], style))
        else:
            for name, group, flags in _WRAPPERS:
                if m[name]:
                    out += tokenize(m[group], style | set(flags))
                    break
    if pos < len(line):
        out += _split_emoji(line[pos:], style)
    return out


@dataclass
class Atom:
    kind: str  # text | space | code | mention | emoji
    text: str
    f: object
    color: tuple
    w: int
    size: int
    style: frozenset = frozenset()


CODE_RE = re.compile(
    r"""(?P<com>--\[\[.*?\]\]|--.*$|\#.*$|//.*$)
   |(?P<str>"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')
   |(?P<kw>\b(?:and|as|async|await|break|class|const|continue|def|do|elif|else|elseif|end|except|export|false|False|for|from|function|if|import|in|let|local|nil|None|not|null|or|repeat|return|then|true|True|try|until|var|while|with)\b)
   |(?P<num>\b\d+(?:\.\d+)?\b)
   |(?P<fn>\b[A-Za-z_]\w*(?=\())""",
    re.X,
)
CODE_COLORS = {"com": (124, 130, 140), "str": (152, 195, 121), "kw": (198, 146, 234), "num": (247, 140, 108), "fn": (97, 175, 239)}
CODE_LANGS = {"lua": "--", "luau": "--", "py": "#", "python": "#", "js": "//", "ts": "//", "javascript": "//", "typescript": "//", "json": ""}


def _highlight(line: str, lang: str, plain: tuple) -> list:
    """-> [(text, colour)]. Unknown languages stay plain, as in Discord."""
    if lang not in CODE_LANGS:
        return [(line, plain)]
    out, pos = [], 0
    for m in CODE_RE.finditer(line):
        kind, text = m.lastgroup, m.group(0)
        if kind == "com" and not (CODE_LANGS[lang] and text.startswith(CODE_LANGS[lang])):
            continue
        out += [(line[pos : m.start()], plain), (text, CODE_COLORS[kind])]
        pos = m.end()
    return out + [(line[pos:], plain)]


def _invite_codes(text: str) -> list:
    return list(dict.fromkeys(INVITE_RE.findall(text or "")))[:5]


def _blocks(markdown: str):
    """-> (kind, line). kind: line | quote | code. Handles ``` fences, > and >>> quotes."""
    parts = (markdown or "").split("```")
    if len(parts) % 2 == 0:  # an unclosed fence is just text
        parts[-2:] = ["```".join(parts[-2:])]
    quote_rest = False
    for i, part in enumerate(parts):
        if i % 2:
            head = re.match(r"^([A-Za-z0-9_+-]*)\n", part)
            yield "code", (head[1].lower() if head else "", part[head.end() if head else 0 :].strip("\n"))
            continue
        if len(parts) > 1:
            part = part.strip("\n")
            if not part:
                continue
        for line in part.split("\n"):
            if line.startswith(">>> "):
                quote_rest, line = True, line[4:]
            if quote_rest:
                yield "quote", line
            elif line.startswith("> "):
                yield "quote", line[2:]
            else:
                yield "line", line


class TextBlock:
    """Wrapped, styled Discord markdown. Laid out once (so its height is known), drawn later."""

    def __init__(self, markdown: str, width: int, assets: dict, color=TEXT, size=None, bold=False, edited=False):
        self.assets, self.width, self.rows = assets, width, []  # rows: (height, indent, deco, [(atom, x)])
        for kind, raw in _blocks(markdown):
            if kind == "code":
                self._code(raw[1], raw[0], width, color)
                continue
            lsize, lbold, muted, indent, deco, text = size or 18, bold, False, 0, None, raw
            if h := re.match(r"^(#{1,3})\s+(.*)$", text):
                lsize, lbold, text = size or {1: 30, 2: 25, 3: 21}[len(h[1])], True, h[2]
            elif text.startswith("-# "):
                lsize, muted, text = 14, True, text[3:]
            elif b := re.match(r"^(\s*)([-*]|\d+\.)\s+(.*)$", text):
                level = 1 if len(b[1]) >= 2 else 0
                indent, text = 26 + 24 * level, b[3]
                deco = ("num", b[2]) if b[2][0].isdigit() else ("dot", level)
            if kind == "quote":
                indent, deco = indent + 16, ("quote", None)
            atoms = self._atoms(tokenize(text), lsize, lbold, MUTED if muted else color)
            self._wrap(atoms, width - indent, int(lsize * 1.45), indent, deco)
        if edited:
            f = font("regular", 13)
            tag = Atom("text", "(edited)", f, MUTED, int(f.getlength("(edited)")), 13)
            last = self.rows[-1] if self.rows else None
            end = max((x + a.w for a, x in last[3]), default=0) if last and last[2] is None else 0
            if last and last[2] is None and end + 6 + tag.w <= width:
                last[3].append((tag, end + 6))
            else:
                self.rows.append((20, 0, None, [(tag, 0)]))
        self.h = sum(r[0] for r in self.rows)

    def _code(self, body, lang, width, color):
        f, lines = font("mono", 16), []
        for line in body.replace("\t", "    ").split("\n"):
            while f.getlength(line) > width - 28 and len(line) > 1:
                cut = max(1, int(len(line) * (width - 28) / f.getlength(line)))
                lines.append(line[:cut])
                line = line[cut:]
            lines.append(line)
        atoms = [_highlight(s, lang, color) for s in lines]
        self.rows.append((len(lines) * 23 + 24, 0, ("block", None), atoms))

    def _atoms(self, tokens, size, bold, color) -> list:
        atoms = []
        for kind, value, style in tokens:
            b, i = bold or "b" in style, "i" in style
            f = font("bolditalic" if b and i else "bold" if b else "italic" if i else "regular", size)
            if kind == "t":
                c = LINK if "l" in style else (WHITE if "b" in style else color)
                for part in re.findall(r"\s+|\S+", value):
                    part = " " if part.isspace() else part
                    atoms.append(Atom("space" if part == " " else "text", part, f, c, int(f.getlength(part)), size, style))
            elif kind == "code":
                cf = font("mono", max(12, size - 3))
                atoms.append(Atom("code", value, cf, TEXT, int(cf.getlength(value)) + 10, size, style))
            elif kind == "mention":
                mf = font("bold", size - 1)
                atoms.append(Atom("mention", value, mf, MENTION_FG, int(mf.getlength(value)) + 8, size, style))
            elif kind == "emoji" and ("e", value) in self.assets:
                atoms.append(Atom("emoji", value, None, color, size + 5, size, style))
        return atoms

    def _wrap(self, atoms, width, lh, indent, deco):
        rows, cur, x = [], [], 0

        def trim():
            while cur and cur[-1][0].kind == "space":
                cur.pop()

        for a in atoms:
            if a.kind == "space":
                if cur:
                    cur.append((a, x))
                    x += a.w
                continue
            if x + a.w > width and cur:
                trim()
                rows.append(cur)
                cur, x = [], 0
            if a.w > width and a.kind in ("text", "code"):  # one huge word: break it up
                extra, piece = (10 if a.kind == "code" else 0), ""
                for ch in a.text:
                    if a.f.getlength(piece + ch) > width - extra and piece:
                        cur.append((Atom(a.kind, piece, a.f, a.color, int(a.f.getlength(piece)) + extra, a.size, a.style), 0))
                        rows.append(cur)
                        cur, piece = [], ""
                    piece += ch
                if piece:
                    x = int(a.f.getlength(piece)) + extra
                    cur.append((Atom(a.kind, piece, a.f, a.color, x, a.size, a.style), 0))
                continue
            cur.append((a, x))
            x += a.w
        trim()
        rows.append(cur)
        for n, row in enumerate(rows):  # bullets only on the first wrapped row, quote bars on all of them
            self.rows.append((lh, indent, deco if n == 0 or (deco and deco[0] == "quote") else None, row))

    def draw(self, cv, x: int, y: int):
        for lh, indent, deco, row in self.rows:
            base, left = y + int(lh * 0.74), x + indent
            if deco and deco[0] == "block":
                cv.rect((x, y + 4, x + self.width, y + lh - 4), 6, fill=CARD_BG, outline=BORDER)
                f = font("mono", 16)
                for n, pieces in enumerate(row):
                    cx = x + 14
                    for text, colour in pieces:
                        cv.text((cx, y + 29 + n * 23), text, f, colour, "ls")
                        cx += f.getlength(text)
                y += lh
                continue
            if deco and deco[0] == "quote":
                cv.rect((x, y, x + 4, y + lh), 2, fill=DIVIDER)
            elif deco and deco[0] == "num":
                cv.text((left - 6, base), deco[1], font("regular", 18), TEXT, "rs")
            elif deco:
                cx, cy = left - 13, y + lh // 2
                cv.ellipse((cx - 3, cy - 3, cx + 3, cy + 3), fill=TEXT if deco[1] == 0 else None, outline=TEXT)
            for a, dx in row:
                ax = left + dx
                if a.kind in ("code", "mention"):
                    cv.rect((ax, base - a.size, ax + a.w, base + 6), 4, fill=CODE_BG if a.kind == "code" else MENTION_BG)
                    cv.text((ax + (5 if a.kind == "code" else 4), base), a.text, a.f, a.color, "ls")
                elif a.kind == "emoji":
                    s = a.size + 3
                    cv.paste(self.assets[("e", a.text)], ax + 1, base - s + 4, s, s)
                else:
                    if "p" in a.style:  # spoilers are shown revealed, on a dark strip
                        cv.rect((ax, base - a.size, ax + a.w, base + 6), 3, fill=DARKEST)
                    cv.text((ax, base), a.text, a.f, a.color, "ls")
                    for flag, ly in (("u", base + 3), ("s", base - int(a.size * 0.3))):
                        if flag in a.style:
                            cv.line((ax, ly, ax + a.w, ly), fill=a.color, width=1)
            y += lh


# ---- drawing helpers


@lru_cache(maxsize=256)
def _scaled(f):
    return f.font_variant(size=int(f.size * SS))


def _s(box):
    return tuple(int(round(v * SS)) for v in box)


class Canvas:
    """A page. Everything is addressed in 1x units and drawn SS times bigger."""

    def __init__(self, w, h):
        self.img = Image.new("RGB", (w * SS, h * SS), BG)
        self.d = ImageDraw.Draw(self.img)

    def text(self, xy, text, f, fill, anchor="la"):
        self.d.text(_s(xy), text, font=_scaled(f), fill=fill, anchor=anchor)

    def rect(self, box, radius=0, fill=None, outline=None, width=1):
        self.d.rounded_rectangle(_s(box), radius * SS, fill=fill, outline=outline, width=width * SS)

    def line(self, pts, fill, width=1):
        self.d.line(_s(pts), fill=fill, width=width * SS)

    def arc(self, box, start, end, fill, width=2):
        self.d.arc(_s(box), start, end, fill=fill, width=width * SS)

    def ellipse(self, box, fill=None, outline=None):
        self.d.ellipse(_s(box), fill=fill, outline=outline, width=SS)

    def paste(self, im, x, y, w, h, radius=0, bg=BG):
        big = im.resize((max(1, w * SS), max(1, h * SS)), LANCZOS)
        if radius:
            mask = Image.new("L", big.size, 0)
            ImageDraw.Draw(mask).rounded_rectangle((0, 0, big.width - 1, big.height - 1), radius * SS, fill=255)
            if big.mode == "RGBA":
                mask = ImageChops.multiply(mask, big.getchannel("A"))
            self.img.paste(big.convert("RGB"), _s((x, y)), mask)
        else:
            self.img.paste(big, _s((x, y)), big if big.mode == "RGBA" else None)


def _draw_avatar(cv, assets, url, name, uid, x, y, size):
    if (im := assets.get(("a", url)) if url else None) is not None:
        cv.paste(im, x, y, size, size, radius=size // 2)
    else:
        cv.ellipse((x, y, x + size, y + size), fill=AVATAR_COLORS[(uid or 0) % len(AVATAR_COLORS)])
        cv.text((x + size / 2, y + size / 2), (name or "?")[:1].upper(), font("bold", int(size * 0.5)), WHITE, "mm")


def _fit(text: str, f, width: int) -> str:
    if f.getlength(text) <= width:
        return text
    while text and f.getlength(text + "...") > width:
        text = text[:-1]
    return text + "..."


def _fmt_dt(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%m/%d/%Y %I:%M %p")


def _fmt_size(n: float) -> str:
    for unit in ("B", "KB", "MB"):
        if n < 1024:
            return f"{n:.0f} B" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


def _fmt_span(seconds: float) -> str:
    mins = int(seconds // 60)
    d, h, m = mins // 1440, mins % 1440 // 60, mins % 60
    return f"{d}d {h}h" if d else f"{h}h {m}m" if h else f"{m}m"


# ---- page elements


class ImageBlock:
    def __init__(self, im, bg, max_size=IMG_MAX, play=False):
        self.im, self.bg, self.play = im, bg, play
        k = min(1, max_size[0] / im.width, max_size[1] / im.height)
        self.w, self.h = max(1, int(im.width * k)), max(1, int(im.height * k))

    def draw(self, cv, x, y):
        cv.paste(self.im, x, y, self.w, self.h, radius=8, bg=self.bg)
        if self.play:
            cx, cy = x + self.w // 2, y + self.h // 2
            cv.ellipse((cx - 28, cy - 28, cx + 28, cy + 28), fill=DARKEST, outline=WHITE)
            cv.d.polygon([_s((cx - 9, cy - 14)), _s((cx - 9, cy + 14)), _s((cx + 15, cy))], fill=WHITE)


class Gallery:
    """The app's picture mosaic: 2 = pair, 4 = 2x2, otherwise a big first row (when needed) then rows of three."""

    def __init__(self, images: list, width: int):
        n, gap = len(images), 5
        if n in (2, 4):
            rows = [2] * (n // 2)
        else:
            rows = ([n % 3] if n % 3 else []) + [3] * (n // 3)
        self.cells, y, i = [], 0, 0
        for count in rows:
            cw = (width - gap * (count - 1)) // count
            ch = int(width * 0.6) if count == 1 else int(cw * 0.66) if n == 4 else cw
            for k in range(count):
                self.cells.append((images[i], k * (cw + gap), y, cw, ch))
                i += 1
            y += ch + gap
        self.h = max(0, y - gap)

    def draw(self, cv, x, y):
        for im, dx, dy, cw, ch in self.cells:
            k = max(cw / im.width, ch / im.height)
            w, h = min(im.width, int(cw / k)), min(im.height, int(ch / k))
            left, top = (im.width - w) // 2, (im.height - h) // 2
            cv.paste(im.crop((left, top, left + w, top + h)), x + dx, y + dy, cw, ch, radius=6)


class Separator:
    def __init__(self, width):
        self.w, self.h = width, 9

    def draw(self, cv, x, y):
        cv.line((x, y + 4, x + self.w, y + 4), fill=DIVIDER)


class Section:
    """Text with a thumbnail on the right."""

    def __init__(self, body, thumb, width):
        self.body, self.thumb, self.width = body, thumb, width
        self.h = max(body.h, thumb.h if thumb else 0)

    def draw(self, cv, x, y):
        self.body.draw(cv, x, y)
        if self.thumb:
            self.thumb.draw(cv, x + self.width - self.thumb.w, y)


class Container:
    """A Components V2 container, its blocks in their original order (buttons stay inside)."""

    def __init__(self, spec: dict, assets):
        self.color, inner = spec.get("color"), CARD_W - 32
        self.parts = []
        for kind, *value in spec["blocks"]:
            if kind == "text":
                self.parts.append(TextBlock(value[0], inner, assets))
            elif kind == "sep":
                self.parts.append(Separator(inner))
            elif kind == "buttons":
                self.parts.append(ButtonRow(value[0], inner, assets))
            elif kind == "section":
                im = assets.get(("i", value[1])) if value[1] else None
                thumb = ImageBlock(im, CARD_BG, (72, 72)) if im is not None else None
                body = TextBlock(value[0], inner - (84 if thumb else 0), assets)
                self.parts.append(Section(body, thumb, inner))
            elif kind == "gallery":
                pics = [im for url in value[0] if (im := assets.get(("i", url))) is not None]
                if len(pics) == 1:
                    self.parts.append(ImageBlock(pics[0], CARD_BG, (inner, 350)))
                elif pics:
                    self.parts.append(Gallery(pics, inner))
        self.parts = [p for p in self.parts if p.h > 0]
        self.h = sum(p.h for p in self.parts) + 10 * (len(self.parts) - 1) + 28 if self.parts else 0

    def draw(self, cv, x, y):
        if self.color:
            cv.rect((x, y, x + CARD_W, y + self.h), 10, fill=tuple(self.color))
        cv.rect((x + (4 if self.color else 0), y, x + CARD_W, y + self.h), 10, fill=CARD_BG, outline=BORDER)
        cy = y + 14
        for p in self.parts:
            p.draw(cv, x + 18, cy)
            cy += p.h + 10


class InviteCard:
    """The invite embed. info is what Discord's invite lookup returned ({} = unknown, None = expired)."""

    def __init__(self, code: str, info: Optional[dict]):
        self.info, self.w, self.h = info, 432, 132

    def draw(self, cv, x, y):
        info = self.info or {}
        channel, guild = info.get("channel") or {}, info.get("guild")
        if self.info is None:
            head, name = "INVITE", "Expired or invalid invite"
        elif guild:
            head, name = "INVITE TO JOIN A SERVER", guild.get("name") or "Server"
        else:
            names = ", ".join(r.get("username", "") for r in channel.get("recipients") or [])
            head, name = "INVITE TO JOIN A GROUP DM", channel.get("name") or names or "Group chat"
        cv.rect((x, y, x + self.w, y + self.h), 6, fill=CARD_BG)
        cv.text((x + 14, y + 22), head, font("bold", 13), MUTED, "lm")
        f = font("bold", 18)
        cv.text((x + self.w // 2, y + 55), _fit(name, f, self.w - 28), f, WHITE, "mm")
        cv.rect((x + 14, y + 78, x + self.w - 14, y + 118), 6, fill=DIVIDER if self.info is None else BUTTON_COLORS["success"])
        cv.text((x + self.w // 2, y + 98), "Unavailable" if self.info is None else "Join", font("bold", 15), WHITE, "mm")


class FileBlock:
    """Files and videos (which can't be decoded here) as Discord's attachment card."""

    def __init__(self, name, size):
        self.f, self.sf = font("regular", 18), font("regular", 14)
        self.name, self.size = _fit(name, self.f, 370), _fmt_size(size) if size else "Sticker"
        self.w, self.h = 440, 66

    def draw(self, cv, x, y):
        cv.rect((x, y, x + self.w, y + self.h), 8, fill=CARD_BG, outline=BORDER)
        cv.rect((x + 14, y + 14, x + 42, y + 52), 4, fill=(201, 205, 251))
        for n in range(3):
            cv.line((x + 20, y + 30 + n * 6, x + 36, y + 30 + n * 6), fill=BLURPLE, width=2)
        cv.text((x + 54, y + 23), self.name, self.f, LINK, "lm")
        cv.text((x + 54, y + 46), self.size, self.sf, MUTED, "lm")


class ButtonRow:
    def __init__(self, buttons: list, width: int, assets):
        self.rows, x, f = [[]], 0, font("bold", 16)
        for label, style, emoji in buttons:
            em = assets.get(("e", emoji)) if emoji else None
            icons = (26 if em is not None else 0) + (20 if style == "link" else 0)
            w = max(60, int(f.getlength(label)) + 32 + icons)
            if x + w > width and self.rows[-1]:
                self.rows.append([])
                x = 0
            self.rows[-1].append((label, style, em, w, x))
            x += w + 8
        self.h = len(self.rows) * 46 - 8 if buttons else 0

    def draw(self, cv, x, y):
        f = font("bold", 16)
        for row in self.rows:
            for label, style, em, w, dx in row:
                bx, tx = x + dx, x + dx + 16
                cv.rect((bx, y, bx + w, y + 38), 8, fill=BUTTON_COLORS.get(style, BUTTON_COLORS["secondary"]))
                if em is not None:
                    cv.paste(em, tx, y + 9, 20, 20)
                    tx += 26
                cv.text((tx, y + 19), label, f, WHITE, "lm")
                if style == "link":  # the little "opens elsewhere" arrow
                    ax = bx + w - 24
                    cv.line((ax, y + 24, ax + 10, y + 14), fill=WHITE, width=2)
                    cv.line((ax + 3, y + 14, ax + 10, y + 14, ax + 10, y + 21), fill=WHITE, width=2)
            y += 46


class Reactions:
    def __init__(self, reactions: list, assets):
        self.f, self.items, x, row = font("bold", 15), [], 0, 0
        for code, name, count, me in reactions:
            em = assets.get(("e", code)) if code else None
            label = str(count) if em is not None else f":{name}: {count}"
            w = int(self.f.getlength(label)) + 20 + (26 if em is not None else 0)
            if x + w > BODY_W and x:
                x, row = 0, row + 1
            self.items.append((em, label, me, w, x, row * 36))
            x += w + 6
        self.h = (row + 1) * 36 - 6 if self.items else 0

    def draw(self, cv, x, y):
        for em, label, me, w, dx, dy in self.items:
            bx, by = x + dx, y + dy
            cv.rect((bx, by, bx + w, by + 30), 8, fill=MENTION_BG if me else CARD_BG, outline=BLURPLE if me else None)
            if em is not None:
                cv.paste(em, bx + 9, by + 5, 20, 20)
            cv.text((bx + w - 10, by + 15), label, self.f, MENTION_FG if me else TEXT, "rm")


class Fields:
    """Embed fields; inline ones share a row (up to three), as in Discord."""

    def __init__(self, fields: list, width: int, assets):
        rows = []
        for name, value, *rest in fields:
            inline = bool(rest and rest[0])
            if inline and rows and rows[-1][0] and len(rows[-1][1]) < 3:
                rows[-1][1].append((name, value))
            else:
                rows.append((inline, [(name, value)]))
        self.cells, y = [], 0
        for _inline, row in rows:
            cw, tallest = (width - 12 * (len(row) - 1)) // len(row), 0
            for n, (name, value) in enumerate(row):
                head = TextBlock(name, cw, assets, color=WHITE, size=16, bold=True)
                body = TextBlock(value, cw, assets, size=16)
                self.cells.append((n * (cw + 12), y, head, body))
                tallest = max(tallest, head.h + body.h)
            y += tallest + 8
        self.h = max(0, y - 8)

    def draw(self, cv, x, y):
        for dx, dy, head, body in self.cells:
            head.draw(cv, x + dx, y + dy)
            body.draw(cv, x + dx, y + dy + head.h)


class Card:
    """An embed / Components V2 container: coloured bar on the left, text, fields, pictures."""

    def __init__(self, spec: dict, assets):
        self.color = tuple(spec["color"]) if spec.get("color") else DIVIDER
        thumb = assets.get(("i", spec["thumb"])) if spec.get("thumb") else None
        self.thumb = ImageBlock(thumb, CARD_BG, (80, 80)) if thumb is not None else None
        text_w = CARD_W - 34 - (96 if self.thumb else 0)
        self.parts = []
        if spec.get("author"):
            self.parts.append(TextBlock(spec["author"], text_w, assets, color=WHITE, size=16, bold=True))
        if spec.get("title"):
            self.parts.append(TextBlock(spec["title"], text_w, assets, color=WHITE, size=19, bold=True))
        if spec.get("text"):
            self.parts.append(TextBlock(spec["text"], text_w, assets, size=17))
        if spec.get("fields"):
            self.parts.append(Fields(spec["fields"], text_w, assets))
        pics = [im for url in spec.get("images", []) if (im := assets.get(("i", url))) is not None]
        if len(pics) > 1:
            self.parts.append(Gallery(pics, CARD_W - 34))
        elif pics:
            self.parts.append(ImageBlock(pics[0], CARD_BG, (CARD_W - 34, 420), play=spec.get("video", False)))
        if spec.get("footer"):
            self.parts.append(TextBlock(spec["footer"], text_w, assets, color=MUTED, size=14))
        text_h = sum(p.h for p in self.parts) + 8 * max(0, len(self.parts) - 1)
        self.h, self.w = max(text_h, self.thumb.h if self.thumb else 0) + 28, CARD_W
        if not self.parts and not self.thumb:
            self.h = 0
        self.buttons = ButtonRow(spec.get("buttons", []), CARD_W, assets)

    def draw(self, cv, x, y):
        cv.rect((x, y, x + self.w, y + self.h - 1), 8, fill=self.color)
        cv.rect((x + 4, y, x + self.w, y + self.h - 1), 6, fill=CARD_BG, outline=BORDER)
        cy = y + 14
        for p in self.parts:
            p.draw(cv, x + 20, cy)
            cy += p.h + 8
        if self.thumb:
            self.thumb.draw(cv, x + self.w - 14 - self.thumb.w, y + 14)


class Stack:
    """Body elements of one message, stacked with a small gap."""

    def __init__(self, elements: list):
        self.parts, y = [], 0
        for el in elements:
            if getattr(el, "h", 0) > 0:
                self.parts.append((y, el))
                y += el.h + STACK_GAP
        self.h = max(0, y - STACK_GAP)

    def draw(self, cv, x, y):
        for dy, el in self.parts:
            el.draw(cv, x, y + dy)


class MessageItem:
    def __init__(self, m: dict, grouped: bool, date_label, assets):
        self.m, self.assets, self.grouped, self.date_label, self.system = m, assets, grouped, date_label, m.get("system")
        y = (44 if date_label else 0) + (2 if grouped else 18)
        self.top = y - (0 if grouped else 4)
        self.reply = None
        if not self.system and (m.get("reply") or m.get("used_by")):
            self.reply_y, self.reply = y, m.get("reply") or {"used_by": m["used_by"]}
            y += 26
        self.header_y = y
        body = []
        if self.system:
            body.append(TextBlock(m["content"], BODY_W - 110, assets, color=MUTED, size=18))
            y += 2
        else:
            y += 0 if grouped else 28
            if m.get("content") or m.get("edited"):
                body.append(TextBlock(m.get("content", ""), BODY_W, assets, edited=m.get("edited", False)))
            pics, files = [], []
            for att in m.get("attachments", []):
                im = assets.get(("i", att["url"])) if att["kind"] == "image" else None
                if im is not None:
                    pics.append(im)
                else:
                    files.append(FileBlock(att["name"], att["size"]))
            if len(pics) > 1:
                body.append(Gallery(pics, 550))
            elif pics:
                body.append(ImageBlock(pics[0], BG))
            body += files
            for st in m.get("stickers", []):
                im = assets.get(("i", st["url"]))
                body.append(ImageBlock(im, BG, (160, 160)) if im is not None else FileBlock(st["name"], 0))
            for code in _invite_codes(m.get("content", "")):
                body.append(InviteCard(code, assets.get(("v", code), {})))
            for spec in m.get("cards", []):
                if "blocks" in spec:
                    body.append(Container(spec, assets))
                else:
                    card = Card(spec, assets)
                    body += [card, card.buttons]
            if m.get("buttons"):
                body.append(ButtonRow(m["buttons"], CARD_W, assets))
            if m.get("reactions"):
                body.append(Reactions(m["reactions"], assets))
        self.body, self.body_y = Stack(body), y
        self.h = y + self.body.h + 4

    def draw(self, cv, y: int):
        m = self.m
        if m.get("ping"):
            cv.rect((0, y + self.top, CHAT_W, y + self.h), 0, fill=PING_BG)
            cv.rect((0, y + self.top, 3, y + self.h), 0, fill=YELLOW)
        if self.date_label:
            ly, f = y + 24, font("bold", 13)
            tw = int(f.getlength(self.date_label))
            cv.line((PAD, ly, CHAT_W - PAD, ly), fill=LINE)
            cv.rect((CHAT_W // 2 - tw // 2 - 10, ly - 10, CHAT_W // 2 + tw // 2 + 10, ly + 10), 0, fill=BG)
            cv.text((CHAT_W // 2, ly), self.date_label, f, MUTED, "mm")
        if self.reply:
            ry, sx, x = y + self.reply_y + 10, PAD + AVATAR // 2, BODY_X
            cv.arc((sx, ry, sx + 16, ry + 16), 180, 270, fill=DIVIDER)  # the curved spine
            cv.line((sx + 1, ry + 8, sx + 1, ry + 20), fill=DIVIDER, width=2)
            cv.line((sx + 8, ry + 1, BODY_X - 6, ry + 1), fill=DIVIDER, width=2)
            r = self.reply
            if who := r.get("used_by") or (r if r.get("name") is not None else None):
                _draw_avatar(cv, self.assets, who.get("avatar"), who["name"], 0, x, ry - 8, 18)
                f, name = font("bold", 15), who["name"]
                cv.text((x + 24, ry + 1), name, f, who.get("color") or WHITE, "lm")
                x += 24 + int(f.getlength(name)) + 7
            f = font("regular", 15)
            text = "used a command" if "used_by" in r else r.get("text") or ""
            cv.text((x, ry + 1), _fit(text, f, CHAT_W - PAD - x), f, MUTED, "lm")
        if self.system and m.get("pin"):
            cx, cy = PAD + AVATAR // 2, y + self.body_y + 12
            cv.rect((cx - 6, cy - 10, cx + 6, cy), 2, fill=MUTED)
            cv.line((cx - 10, cy + 1, cx + 10, cy + 1), fill=MUTED, width=3)
            cv.line((cx, cy + 2, cx, cy + 11), fill=MUTED, width=2)
        elif self.system:
            cx, cy = PAD + AVATAR // 2, y + self.body_y + 13
            cv.line((cx - 8, cy, cx + 8, cy), fill=GREEN, width=2)
            cv.line((cx + 2, cy - 6, cx + 8, cy, cx + 2, cy + 6), fill=GREEN, width=2)
            cv.text((CHAT_W - PAD, cy), f"{m['ts'].astimezone(timezone.utc):%I:%M}", font("regular", 13), MUTED, "rm")
        elif not self.grouped:
            hy = y + self.header_y
            _draw_avatar(cv, self.assets, m.get("avatar"), m["author"], m.get("author_id"), PAD, hy + 2, AVATAR)
            f = font("bold", 18)
            name = _fit(m["author"], f, 220)
            cv.text((BODY_X, hy + 14), name, f, m.get("color") or WHITE, "lm")
            x = BODY_X + int(f.getlength(name)) + 7
            for tag in m.get("tags", []):
                tf, check = font("bold", 11), tag == "APP" and m.get("verified")
                tw = int(tf.getlength(tag)) + 10 + (12 if check else 0)
                cv.rect((x, hy + 6, x + tw, hy + 23), 4, fill=GREEN if tag == "STAFF" else BLURPLE)
                if check:
                    cv.line((x + 5, hy + 14, x + 8, hy + 18, x + 13, hy + 10), fill=WHITE, width=2)
                cv.text((x + tw - 5, hy + 15), tag, tf, WHITE, "rm")
                x += tw + 7
            if clan := m.get("clan"):
                cf = font("bold", 12)
                cw = int(cf.getlength(clan)) + 12
                cv.rect((x, hy + 6, x + cw, hy + 23), 5, fill=CARD_BG, outline=BORDER)
                cv.text((x + cw / 2, hy + 15), clan, cf, WHITE, "mm")
                x += cw + 7
            cv.text((x + 2, hy + 15), _fmt_dt(m["ts"]), font("regular", 13), MUTED, "lm")
        else:  # grouped: a small time in the gutter, so every line in the record is datable
            cv.text((PAD + AVATAR // 2, y + self.body_y + 15), f"{m['ts'].astimezone(timezone.utc):%I:%M}", font("regular", 12), MUTED, "mm")
        self.body.draw(cv, BODY_X, y + self.body_y)


class SummaryItem:
    """The channel's own welcome block, as the app shows it at the top."""

    def __init__(self, channel_name, msgs, closed_by, reason, when, assets, topic=None):
        width = CHAT_W - 2 * PAD
        about = f"This is the start of the #{channel_name} **private** channel." + (f" {topic}" if topic else "")
        self.parts = [
            TextBlock(f"## Welcome to #{channel_name}!", width, assets),
            TextBlock(about, width, assets),
            TextBlock(f"-# {reason}. Saved by @{closed_by}", width, assets),
        ]
        self.h = 108 + sum(p.h + 6 for p in self.parts)

    def draw(self, cv, y):
        cv.ellipse((PAD, y + 20, PAD + 72, y + 92), fill=CARD_BG)
        cv.text((PAD + 33, y + 58), "#", font("regular", 46), WHITE, "mm")
        cv.arc((PAD + 45, y + 35, PAD + 55, y + 47), 180, 360, fill=WHITE)
        cv.rect((PAD + 42, y + 41, PAD + 58, y + 53), 2, fill=WHITE)
        y += 104
        for p in self.parts:
            p.draw(cv, PAD, y)
            y += p.h + 6


class Screenshot:
    """One uploaded picture, whole, after the chat so the numbers stay readable."""

    def __init__(self, im, n, total):
        self.pic, self.label = ImageBlock(im, BG, (CHAT_W - 2 * PAD, 1500)), f"Screenshot {n} of {total}"
        self.h = self.pic.h + 48

    def draw(self, cv, y):
        cv.text((PAD, y + 24), self.label, font("bold", 14), MUTED, "lm")
        self.pic.draw(cv, PAD, y + 40)


class FooterItem:
    """The end of the ticket: the message box, locked."""

    def __init__(self, when: datetime):
        self.when, self.h = when, 108

    def draw(self, cv, y):
        cv.rect((PAD, y + 20, CHAT_W - PAD, y + 72), 16, fill=CARD_BG, outline=BORDER)
        lx, mid = PAD + 28, y + 46
        cv.arc((lx - 6, mid - 12, lx + 6, mid + 2), 180, 360, fill=MUTED)
        cv.rect((lx - 9, mid - 5, lx + 9, mid + 10), 3, fill=MUTED)
        cv.text((PAD + 50, mid), "This ticket is closed.", font("regular", 17), MUTED, "lm")
        cv.text((CHAT_W // 2, y + 90), f"Saved {_fmt_dt(self.when)}. All times in UTC.", font("regular", 12), MUTED, "mm")


# ---- pages and the PDF


def _paginate(items: list, max_h: int) -> list:
    pages, cur, h = [], [], 0
    for it in items:
        if cur and h + it.h > max_h:
            pages.append(cur)
            cur, h = [], 0
        cur.append(it)
        h += it.h
    return pages + [cur]


def _draw_members(cv, members: list, assets):
    """The right-hand member list: who spoke in the ticket, grouped like the desktop app."""
    bottom = cv.img.height // SS
    cv.rect((CHAT_W, HEADER_H + 1, WIDTH, bottom), 0, fill=HEAD_BG)
    y = HEADER_H + 24
    for title, group in (("Staff", [m for m in members if m["staff"] and not m["bot"]]),
                         ("Members", [m for m in members if not m["staff"] and not m["bot"]]),
                         ("Apps", [m for m in members if m["bot"]])):
        if not group:
            continue
        cv.text((CHAT_W + 16, y), f"{title} \u2014 {len(group)}", font("bold", 13), MUTED, "lm")
        y += 16
        for m in group[:8]:
            _draw_avatar(cv, assets, m.get("avatar"), m["author"], m.get("author_id"), CHAT_W + 16, y + 4, 32)
            f = font("bold", 15)
            cv.text((CHAT_W + 58, y + 20), _fit(m["author"], f, MEMBERS_W - 70), f, m.get("color") or TEXT, "lm")
            y += 42
        y += 20


def _render_page(page, n, total, channel_name, meta, assets) -> Image.Image:
    cv = Canvas(WIDTH, max(560, HEADER_H + sum(it.h for it in page) + 16))
    cv.line((0, HEADER_H, CHAT_W, HEADER_H), fill=LINE)
    f = font("bold", 18)
    name = "# " + _fit(channel_name, f, 340)
    cv.text((PAD, 30), name, f, WHITE, "lm")
    x = PAD + int(f.getlength(name)) + 14
    if topic := meta.get("topic"):
        cv.line((x, 20, x, 40), fill=DIVIDER)
        small = font("regular", 14)
        cv.text((x + 14, 30), _fit(topic, small, WIDTH - x - 220), small, MUTED, "lm")
    cv.rect((WIDTH - PAD - 160, 17, WIDTH - PAD, 43), 6, fill=DARKEST, outline=BORDER)
    cv.text((WIDTH - PAD - 150, 30), f"Page {n} of {total}", font("regular", 13), MUTED, "lm")
    _draw_members(cv, meta.get("members") or [], assets)
    y = HEADER_H + 4
    for it in page:
        it.draw(cv, y)
        y += it.h
    return cv.img


def make_pdf(pages: list, dpi: float) -> bytes:
    """Tiny PDF writer: one JPEG per page [(jpeg_bytes, width_px, height_px)]. No extra library needed."""
    objs = [b"", b""]  # 1 = catalog, 2 = page tree (filled in below)
    kids = []
    for jpg, w, h in pages:
        wp, hp = round(w * 72 / dpi, 2), round(h * 72 / dpi, 2)
        no = len(objs) + 1
        content = f"q {wp} 0 0 {hp} 0 0 cm /Im0 Do Q".encode()
        objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {wp} {hp}] /Contents {no + 1} 0 R /Resources << /XObject << /Im0 {no + 2} 0 R >> >> >>".encode())
        objs.append(f"<< /Length {len(content)} >>\nstream\n".encode() + content + b"\nendstream")
        objs.append(
            f"<< /Type /XObject /Subtype /Image /Width {w} /Height {h} /ColorSpace /DeviceRGB "
            f"/BitsPerComponent 8 /Filter /DCTDecode /Length {len(jpg)} >>\nstream\n".encode() + jpg + b"\nendstream"
        )
        kids.append(no)
    objs[0] = b"<< /Type /Catalog /Pages 2 0 R >>"
    objs[1] = f"<< /Type /Pages /Kids [{' '.join(f'{k} 0 R' for k in kids)}] /Count {len(kids)} >>".encode()
    out, offsets = io.BytesIO(), []
    out.write(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    for i, data in enumerate(objs, 1):
        offsets.append(out.tell())
        out.write(f"{i} 0 obj\n".encode() + data + b"\nendobj\n")
    xref = out.tell()
    out.write(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode())
    for off in offsets:
        out.write(f"{off:010d} 00000 n \n".encode())
    out.write(f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return out.getvalue()


# ---- reading a channel


def _colour(c):
    """discord.Colour / int / None -> (r, g, b) or None."""
    v = getattr(c, "value", c)
    return None if not isinstance(v, int) or v == 0 else ((v >> 16) & 255, (v >> 8) & 255, v & 255)


def _walk(component):
    yield component
    for attr in ("children", "components", "items"):
        for child in getattr(component, attr, None) or []:
            yield from _walk(child)
    if (acc := getattr(component, "accessory", None)) is not None:
        yield from _walk(acc)


def _btn_emoji(e):
    if e is None:
        return None
    if getattr(e, "id", None):
        return "c" + str(e.id)
    return twemoji_code(e.name) if getattr(e, "name", None) else None


def _media_url(item):
    media = getattr(item, "media", item)
    return getattr(media, "url", None) or getattr(media, "proxy_url", None)


def _resolver(guild, mentions):
    names = {u.id: u.display_name for u in mentions or []}

    def user(m):
        uid = int(m[1])
        name = names.get(uid) or (guild.get_member(uid).display_name if guild is not None and guild.get_member(uid) else None)
        return f"{MARK_L}@{name or uid}{MARK_R}"

    def role(m):
        r = guild.get_role(int(m[1])) if guild is not None else None
        return f"{MARK_L}@{r.name if r else 'role'}{MARK_R}"

    def chan(m):
        c = guild.get_channel(int(m[1])) if guild is not None else None
        return f"{MARK_L}#{c.name if c else 'channel'}{MARK_R}"

    def stamp(m):
        try:
            dt = datetime.fromtimestamp(int(m[1]), timezone.utc)
            return f"{dt:%B} {dt.day}, {dt.year}" if m[2] in ("D", "d", "R") else _fmt_dt(dt)
        except (OverflowError, OSError, ValueError):  # <t:99999999999999999> from a troll
            return m[0]

    def resolve(text: str) -> str:
        text = (text or "").replace(MARK_L, "").replace(MARK_R, "")
        text = re.sub(r"<@!?(\d+)>", user, text)
        text = re.sub(r"<@&(\d+)>", role, text)
        text = re.sub(r"<#(\d+)>", chan, text)
        return re.sub(r"<t:(-?\d+)(?::([a-zA-Z]))?>", stamp, text)

    return resolve


_DEFAULT_TYPES = {getattr(discord.MessageType, n, None) for n in ("default", "reply", "chat_input_command", "context_menu_command")}


def _component_blocks(comp, resolve) -> list:
    """One component -> ordered [(kind, ...)] blocks: text, section, gallery, sep, buttons."""
    name = type(comp).__name__.lower()
    if "textdisplay" in name:
        return [("text", resolve(comp.content))]
    if "separator" in name:
        return [("sep",)]
    if "mediagallery" in name:
        return [("gallery", [u for u in map(_media_url, comp.items) if u])]
    if "section" in name:
        text = "\n".join(resolve(c.content) for c in comp.children if getattr(c, "content", None))
        acc = comp.accessory
        if "button" in type(acc).__name__.lower():
            return [("text", text)] + _component_blocks(acc, resolve)
        return [("section", text, _media_url(acc))]
    if name == "button":
        label, emoji = comp.label or "", _btn_emoji(comp.emoji)
        return [("buttons", [(label, comp.style.name, emoji)])] if label or emoji else []
    out = []
    for child in getattr(comp, "children", None) or []:
        out += _component_blocks(child, resolve)
    if "actionrow" in name:  # its buttons sit side by side
        buttons = [b for kind, *v in out if kind == "buttons" for b in v[0]]
        return [("buttons", buttons)] if buttons else []
    return out


def extract_message(message, guild):
    """discord.Message -> plain dict the renderer understands (None if there is nothing to show)."""
    resolve = _resolver(guild, getattr(message, "mentions", None))
    author = message.author
    is_system = message.type not in _DEFAULT_TYPES
    is_staff = bool(
        (ADMIN_ID and author.id == ADMIN_ID) or (STAFF_ROLE_ID and hasattr(author, "get_role") and author.get_role(STAFF_ROLE_ID))
    )
    m = {
        "ts": message.created_at, "author_id": author.id, "author": author.display_name,
        "avatar": str(author.display_avatar.with_size(128).url), "color": _colour(getattr(author, "colour", None)),
        "verified": bool(getattr(getattr(author, "public_flags", None), "verified_bot", False)),
        "edited": bool(getattr(message, "edited_at", None)) and not author.bot, "ping": bool(getattr(message, "mention_everyone", False) or (getattr(message, "mentions", None) and not getattr(message, "reference", None))),
        "pin": getattr(message.type, "name", "") == "pins_add",
        "clan": getattr(getattr(author, "primary_guild", None), "tag", None),
        "reactions": [], "stickers": [], "used_by": None, "content": "", "attachments": [], "cards": [],
        "buttons": [], "reply": None, "system": is_system, "bot": bool(author.bot), "staff": is_staff,
        "tags": (["APP"] if author.bot else []) + (["STAFF"] if is_staff and not author.bot else []),
    }
    if is_system:
        m["content"] = resolve(getattr(message, "system_content", "") or "")
        return m if m["content"] else None
    m["content"] = resolve(message.content or "")
    for snap in getattr(message, "message_snapshots", None) or []:
        quoted = "\n".join("> " + line for line in (resolve(snap.content) or "(attachment)").split("\n"))
        m["content"] += ("\n" if m["content"] else "") + "-# *Forwarded*\n" + quoted
        for att in snap.attachments:
            kind = "image" if (att.content_type or "").startswith("image/") and "svg" not in att.content_type else "file"
            m["attachments"].append({"name": att.filename, "url": att.url, "kind": kind, "size": att.size or 0})
    for r in getattr(message, "reactions", None) or []:
        code = _btn_emoji(r.emoji) if not isinstance(r.emoji, str) else twemoji_code(r.emoji)
        m["reactions"].append((code, getattr(r.emoji, "name", r.emoji), r.count, bool(r.me)))
    m["stickers"] = [{"name": s.name, "url": s.url} for s in getattr(message, "stickers", None) or []]
    if (used := getattr(getattr(message, "interaction_metadata", None), "user", None)) is not None:
        m["used_by"] = {"name": used.display_name, "avatar": str(used.display_avatar.with_size(32).url), "color": _colour(getattr(used, "colour", None))}

    ref = getattr(message, "reference", None)
    if ref is not None:
        target = getattr(ref, "resolved", None) or getattr(ref, "cached_message", None)
        if isinstance(target, discord.Message):
            snippet = target.content or ("Click to see attachment" if target.attachments else "(message)")
            m["reply"] = {
                "name": target.author.display_name, "avatar": str(target.author.display_avatar.with_size(32).url),
                "color": _colour(getattr(target.author, "colour", None)),
                "text": re.sub(r"\s+", " ", resolve(snippet)).replace(MARK_L, "").replace(MARK_R, "")[:100],
            }
        else:
            m["reply"] = {"name": None, "text": "Original message was deleted"}

    for att in message.attachments:
        ctype = (att.content_type or "").lower()
        kind = "image" if ctype.startswith("image/") and "svg" not in ctype else "file"
        m["attachments"].append({"name": att.filename, "url": att.url, "kind": kind, "size": att.size or 0})

    shown = set()
    for comp in message.components or []:
        try:
            blocks = _component_blocks(comp, resolve)
            for kind, *v in blocks:
                urls = v[0] if kind == "gallery" else [v[1]] if kind == "section" and v[1] else []
                shown.update(os.path.basename(urlparse(u).path) for u in urls)
            if "container" in type(comp).__name__.lower():
                color = _colour(getattr(comp, "accent_colour", None) or getattr(comp, "accent_color", None))
                if blocks:
                    m["cards"].append({"color": color, "blocks": blocks})
            else:
                for kind, *v in blocks:
                    if kind == "text":
                        m["content"] = (m["content"] + "\n" if m["content"] else "") + v[0]
                    elif kind == "buttons":
                        m["buttons"].extend(v[0])
        except Exception as e:  # a strange component must never break the whole transcript
            print(f"[transcript] skipped a component: {e!r}")
    # a picture shown by a component isn't drawn a second time as a loose attachment
    m["attachments"] = [a for a in m["attachments"] if a["name"] not in shown]

    for e in message.embeds or []:
        kind = getattr(e, "type", "rich")
        if kind in ("rich", "link", "article", "video"):
            thumb = (e.thumbnail.proxy_url or e.thumbnail.url) if e.thumbnail else None
            big = kind == "video"
            m["cards"].append({
                "color": _colour(e.color), "author": resolve(e.author.name) if e.author and e.author.name else getattr(getattr(e, "provider", None), "name", None), "video": big,
                "title": resolve(e.title) if e.title else None, "text": resolve(e.description) if e.description else None,
                "fields": [(resolve(f.name), resolve(f.value), f.inline) for f in e.fields],
                "footer": resolve(e.footer.text) if e.footer and e.footer.text else None,
                "images": [u for u in (((e.image.proxy_url or e.image.url) if e.image else None) or (thumb if big else None),) if u],
                "thumb": None if big else thumb, "buttons": [],
            })
    return m if (m["content"] or m["attachments"] or m["cards"] or m["buttons"] or m["stickers"]) else None


def _needs(msgs, extra_emoji=()) -> dict:
    """Everything that has to be downloaded: key -> url."""
    need, images, text = {}, [], []
    for m in msgs:
        need[("a", m["avatar"])] = m["avatar"]
        if m.get("used_by"):
            need[("a", m["used_by"]["avatar"])] = m["used_by"]["avatar"]
        images += [s["url"] for s in m.get("stickers", [])]
        if m.get("reply") and m["reply"].get("avatar"):
            need[("a", m["reply"]["avatar"])] = m["reply"]["avatar"]
            text.append(m["reply"].get("text") or "")
        images += [a["url"] for a in m["attachments"] if a["kind"] == "image"]
        text.append(m["content"])
        for c in m["cards"]:
            for kind, *v in c.get("blocks", []):
                if kind == "gallery":
                    images += v[0]
                elif kind in ("text", "section"):
                    text.append(v[0])
                    images += v[1:]
                elif kind == "buttons":
                    extra_emoji = list(extra_emoji) + [b[2] for b in v[0] if b[2]]
            images += c.get("images", []) + ([c["thumb"]] if c.get("thumb") else [])
            text += [c.get("text") or "", c.get("title") or "", c.get("author") or "", c.get("footer") or ""]
            text += [f"{n} {v}" for n, v, *_ in c.get("fields", [])]
    for url in list(dict.fromkeys(filter(None, images)))[:MAX_IMAGES]:
        need[("i", url)] = url
    blob = "\n".join(text)
    extra_emoji = list(extra_emoji) + [r[0] for m in msgs for r in m.get("reactions", []) if r[0]]
    codes = set(extra_emoji) | {twemoji_code(x) for x in EMOJI_RE.findall(blob)} | {"c" + i for i in re.findall(r"<a?:\w+:(\d+)>", blob)}
    for m in msgs:
        codes.update(e for _l, _s, e in m["buttons"] + [b for c in m["cards"] for b in c.get("buttons", [])] if e)
    for code in sorted(codes)[:MAX_EMOJIS]:
        need[("e", code)] = CUSTOM_EMOJI.format(id=code[1:]) if code.startswith("c") else TWEMOJI.format(code=code)
    return need


def _decode(data: bytes, key) -> Optional[Image.Image]:
    try:
        im = Image.open(io.BytesIO(data))
        im.load()
        im = im.convert("RGBA")
        im.thumbnail((128, 128) if key[0] in ("a", "e") else (1600, 1600), LANCZOS)
        return im
    except Exception:
        return None


async def _fetch_assets(need: dict) -> dict:
    """key -> decoded image, for everything that could be downloaded (the rest is simply missing)."""
    if not need:
        return {}
    sem, limit = asyncio.Semaphore(12), 12_000_000

    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:

        async def one(key, url):
            async with sem:
                if not _allowed_url(url):
                    return key, None
                try:
                    async with session.get(url, allow_redirects=False) as r:
                        if r.status != 200 or (r.content_length or 0) > limit:
                            return key, None
                        data = await r.content.read(limit + 1)
                        return key, (data if len(data) <= limit else None)
                except Exception:
                    return key, None

        results = await asyncio.gather(*(one(k, u) for k, u in need.items()))
    assets = {}
    for key, data in results:
        if data and (im := await asyncio.to_thread(_decode, data, key)) is not None:
            assets[key] = im
    return assets


async def _fetch_invites(msgs: list) -> dict:
    """("v", code) -> invite info, or None when Discord says it's gone. Lookup failures are left out."""
    codes = list(dict.fromkeys(c for m in msgs for c in _invite_codes(m["content"])))[:25]
    out = {}
    if not codes:
        return out
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
        for code in codes:  # one at a time: this endpoint is rate limited
            try:
                async with session.get(INVITE_API.format(code=code), allow_redirects=False) as r:
                    if r.status == 200:
                        out[("v", code)] = await r.json()
                    elif r.status == 404:
                        out[("v", code)] = None
            except Exception as e:
                print(f"[transcript] invite lookup failed: {e!r}")
    return out


# ---- the result


@dataclass
class Transcript:
    pdf: bytes
    filename: str
    count: int  # rendered messages
    opened_at: Optional[datetime]
    closed_at: datetime
    authors: dict = field(default_factory=dict)  # author id -> (name, message count, is staff)
    invites: list = field(default_factory=list)  # invite codes posted by people in the ticket


def _uploads(msgs) -> list:
    """Pictures people uploaded (not game thumbnails from Roblox), in chat order."""
    urls = []
    for m in msgs:
        urls += [a["url"] for a in m["attachments"] if a["kind"] == "image"]
        urls += [u for c in m["cards"] for kind, *v in c.get("blocks", []) if kind == "gallery" for u in v[0]]
    return [u for u in dict.fromkeys(urls) if "discordapp" in (urlparse(u).hostname or "")]


def _build_items(msgs, assets) -> list:
    items, prev, prev_day = [], None, None
    for m in msgs:
        day = m["ts"].astimezone(timezone.utc).date()
        label = f"{day:%B} {day.day}, {day.year}" if day != prev_day else None
        grouped = bool(
            prev and not label and not m["system"] and not prev["system"] and not m["reply"] and not m.get("used_by")
            and prev["author_id"] == m["author_id"] and (m["ts"] - prev["ts"]).total_seconds() < GROUP_SECONDS
        )
        items.append(MessageItem(m, grouped, label, assets))
        prev, prev_day = m, day
    return items


def _render_pdf(msgs, assets, channel_name, closed_by, reason, size_limit, meta=None) -> bytes:
    meta, now = dict(meta or {}), datetime.now(timezone.utc)
    meta["members"] = list({m["author_id"]: m for m in msgs if not m["system"]}.values())
    items = [SummaryItem(channel_name, msgs, closed_by, reason, now, assets, meta.get("topic"))] + _build_items(msgs, assets) + [FooterItem(now)]
    shots = [im for url in _uploads(msgs) if (im := assets.get(("i", url))) is not None]
    items += [Screenshot(im, n, len(shots)) for n, im in enumerate(shots, 1)]
    pages, pdf = _paginate(items, PDF_PAGE_HEIGHT), b""
    # shrink (relative to the 2x drawing) until Discord accepts it
    for scale, quality in ((1.0, 85), (0.75, 80), (0.6, 74), (0.5, 68), (0.4, 58)):
        jpegs = []
        for n, page in enumerate(pages, 1):  # one page in memory at a time
            im = _render_page(page, n, len(pages), channel_name, meta, assets)
            if scale < 1:
                im = im.resize((int(im.width * scale), int(im.height * scale)), LANCZOS)
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=quality, subsampling=0, optimize=True)
            jpegs.append((buf.getvalue(), im.width, im.height))
        pdf = make_pdf(jpegs, PDF_DPI * SS * scale)
        if len(pdf) <= size_limit:
            break
    return pdf


async def build_transcript(channel, closed_by, reason: str, size_limit: int) -> Transcript:
    """Reads the whole channel and returns it as a PDF. Raises ValueError if it can't be made small enough."""
    guild, msgs = getattr(channel, "guild", None), []
    async for message in channel.history(limit=MAX_MESSAGES, oldest_first=True):
        try:
            m = extract_message(message, guild)
        except Exception as e:  # one odd message must never stop a ticket from closing
            print(f"[transcript] skipped message {message.id}: {e!r}")
            continue
        if m:
            msgs.append(m)
    icon = getattr(guild, "icon", None)
    meta = {"topic": getattr(channel, "topic", None), "guild": getattr(guild, "name", None), "icon": str(icon.with_size(128).url) if icon else None}
    need = _needs(msgs)
    if meta["icon"]:
        need[("a", meta["icon"])] = meta["icon"]
    assets = await _fetch_assets(need)
    assets.update(await _fetch_invites(msgs))
    name = getattr(channel, "name", "ticket")
    pdf = await asyncio.to_thread(_render_pdf, msgs, assets, name, getattr(closed_by, "display_name", None) or "unknown", reason, size_limit, meta)
    if len(pdf) > size_limit:
        raise ValueError("transcript is too big for Discord's upload limit")
    counts = Counter(m["author_id"] for m in msgs if not m["bot"] and not m["system"])
    authors = {}
    for m in msgs:
        if m["author_id"] in counts and m["author_id"] not in authors:
            authors[m["author_id"]] = (m["author"], counts[m["author_id"]], m["staff"])
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "-", name).strip("-") or "ticket"
    return Transcript(pdf, f"transcript-{safe}.pdf", len(msgs), msgs[0]["ts"] if msgs else None, datetime.now(timezone.utc), authors,
                      list(dict.fromkeys(c for m in msgs if not m["bot"] for c in _invite_codes(m["content"]))))


# ============================================================ TICKETS

_closing: set = set()  # channel ids being closed right now (stops double-clicks / two staff at once)
_category_lock: Optional[asyncio.Lock] = None
DISCORD_EPOCH_MS = 1_420_070_400_000  # Discord ids are snowflakes: the first 42 bits are ms since 2015-01-01
ID_DIGITS = (17, 20)


def deal_text(key: str, price: Optional[int], percent: Optional[int]) -> str:
    return f"${price:,} for {percent}%" if key == "revenue_share" else DEAL_LABELS[key]


def parse_discord_id(text: str) -> Optional[int]:
    """A Discord user id (17-20 digits), a <@mention> or a discord.com/users/ link -> the id. It must also decode
    to a date between 2015 and now, so random numbers fail."""
    text = (text or "").strip()
    digits = rf"\d{{{ID_DIGITS[0]},{ID_DIGITS[1]}}}"
    m = re.fullmatch(rf"<@!?({digits})>|({digits})", text) or re.search(rf"discord(?:app)?\.com/users/({digits})", text)
    if not m:
        return None
    value = int(next(g for g in m.groups() if g))
    return None if value >= 1 << 64 or (value >> 22) + DISCORD_EPOCH_MS > time.time() * 1000 + 86_400_000 else value


def discord_id_problem(text: str) -> str:
    """Why `text` isn't a Discord id, in words a scout understands."""
    text, lo, hi = (text or "").strip(), *ID_DIGITS
    if text.isdigit():
        if len(text) < lo:
            return f"`{text}` has only {len(text)} digits. A Discord user ID has {lo}-{hi} digits (that looks like a Roblox ID, which is not what I need here)."
        if len(text) > hi:
            return f"`{text[:30]}` has {len(text)} digits. A Discord user ID has {lo}-{hi} digits."
        return f"`{text}` isn't a real Discord ID (it doesn't decode to a valid date). Copy it again with Developer Mode on."
    return (
        "That isn't a Discord user ID. Turn on Developer Mode, right-click the owner, choose **Copy User ID** "
        f"and paste the {lo}-{hi} digit number (an @mention or discord.com/users/ link also works)."
    )


def roblox_owner(data: dict):
    """(Roblox user id, name) of the game's owner as Roblox reports it. Information only."""
    owner = (data.get("links") or {}).get("owner")
    if not owner:
        return None, None
    m = re.search(r"/users/(\d+)/", owner.get("url") or "")
    return (int(m[1]) if m else None), owner.get("name")


def can_manage(member, rec: Optional[dict]) -> bool:
    """Admin, the scout who submitted, the staff role, or anyone with Manage Channels."""
    if is_admin(member.id) or (rec and rec["scout_id"] == member.id):
        return True
    return isinstance(member, discord.Member) and bool(
        (STAFF_ROLE_ID and member.get_role(STAFF_ROLE_ID)) or member.guild_permissions.manage_channels
    )


def can_close(member, channel, rec: Optional[dict]) -> bool:
    """Executives (anytime), the scout who submitted, or staff. The channel topic names the scout if the record is gone."""
    scout = re.search(r"scout (\d+)", getattr(channel, "topic", None) or "")
    return is_executive(member) or can_manage(member, rec or ({"scout_id": int(scout[1])} if scout else None))


def find_ticket(guild, uid: int):
    """The open ticket channel of a game, going by Discord itself (works even if the database lost it)."""
    return next((c for c in guild.text_channels if f"universe {uid} •" in (c.topic or "")), None)


def _game_link(rec: dict) -> str:
    return f"https://www.roblox.com/games/{rec['place_id']}"


def find_transcript_channel(guild) -> Optional[discord.TextChannel]:
    """TRANSCRIPT_CHANNEL_ID if set, else by name (exact first, then any text channel containing it)."""
    if TRANSCRIPT_CHANNEL_ID and (found := guild.get_channel(TRANSCRIPT_CHANNEL_ID)):
        return found
    want = TRANSCRIPT_CHANNEL_NAME.lower().lstrip("#")
    return next((c for c in guild.text_channels if c.name.lower() == want), None) or next(
        (c for c in guild.text_channels if want in c.name.lower()), None
    )


def ticket_categories(guild) -> list:
    want = TICKET_CATEGORY_NAME.lower()
    return sorted((c for c in guild.categories if want in c.name.lower()), key=lambda c: c.position)


async def pick_ticket_category(guild, force_new: bool = False) -> Optional[discord.CategoryChannel]:
    """The first ticket category with room; if all are full (or none exists) a new one is made below the last."""
    cats = ticket_categories(guild)
    if not force_new:
        for cat in cats:
            if len(cat.channels) < MAX_CHANNELS_PER_CATEGORY:
                return cat
    try:
        if cats:
            base = re.sub(r"\s*\d+\s*$", "", cats[0].name).strip() or cats[0].name
            taken, n = {c.name.lower() for c in guild.categories}, len(cats) + 1
            while f"{base} {n}".lower() in taken:
                n += 1
            return await guild.create_category(
                f"{base} {n}", overwrites=cats[0].overwrites, position=cats[-1].position + 1, reason="Ticket category full"
            )
        return await guild.create_category(
            TICKET_CATEGORY_NAME.title(),
            overwrites={
                guild.default_role: discord.PermissionOverwrite(view_channel=False),
                guild.me: discord.PermissionOverwrite(view_channel=True, manage_channels=True, send_messages=True),
            },
            reason="First ticket category",
        )
    except discord.HTTPException as e:
        print(f"[tickets] couldn't create a ticket category: {e!r}")
        return None


async def _report_error(interaction: discord.Interaction, error: Exception, text: str):
    traceback.print_exception(type(error), error, error.__traceback__)
    try:
        send = interaction.followup.send if interaction.response.is_done() else interaction.response.send_message
        await send(text, ephemeral=True)
    except discord.HTTPException:
        pass


class CloseSubmissionButton(discord.ui.DynamicItem[discord.ui.Button], template=r"submission:close:(?P<uid>\d+)"):
    """Survives restarts: Discord only sends the custom_id, which carries the universe id."""

    def __init__(self, uid):
        super().__init__(
            discord.ui.Button(style=discord.ButtonStyle.danger, label="Close Submission", emoji="🔒", custom_id=f"submission:close:{uid}")
        )
        self.uid = int(uid)

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match):
        return cls(match["uid"])

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)  # Discord shows "didn't respond" after 3 seconds
        rec = await db.submission_by_channel(interaction.channel_id)
        if not can_close(interaction.user, interaction.channel, rec):
            return await interaction.followup.send("Only Executives, staff or the scout who submitted this can close it.", ephemeral=True)
        await interaction.followup.send(
            "Close this submission? A transcript is saved first, then the channel is deleted.", view=ConfirmClose(), ephemeral=True
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        await _report_error(interaction, error, "Something went wrong closing this submission. Check the bot console.")


class ConfirmClose(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=60)

    async def on_error(self, interaction: discord.Interaction, error: Exception, item) -> None:
        await _report_error(interaction, error, "Something went wrong. Check the bot console.")

    @discord.ui.button(label="Yes, close it", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stop()
        rec = await db.submission_by_channel(interaction.channel_id)
        if not can_close(interaction.user, interaction.channel, rec):
            return await interaction.response.edit_message(content="This submission can't be closed from here.", view=None)
        await interaction.response.edit_message(content="🔒 Saving the transcript and closing...", view=None)
        try:
            await interaction.channel.send(
                f"🔒 Submission closed by {interaction.user.mention}. Saving the transcript...", allowed_mentions=discord.AllowedMentions.none()
            )
        except discord.HTTPException:
            pass
        ok, note = await close_ticket(interaction.client, interaction.channel, interaction.user)
        try:  # shown even after the channel is gone (it is the ephemeral reply)
            await interaction.edit_original_response(content=note if ok else f"⚠️ {note}")
        except discord.HTTPException:
            pass

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stop()
        await interaction.response.edit_message(content="Cancelled, the submission stays open.", view=None)


class SubmissionView(GameView):
    """The normal game card with a submission header on top: Game link | Creator Dashboard | Owner Discord | Close."""

    def __init__(self, data: dict, proof_name: str, rec: dict):
        super().__init__(data, [], detailed=True)  # the proof lives in the top container
        uid = rec["uid"]
        link = lambda label, url, emoji: discord.ui.Button(style=discord.ButtonStyle.link, label=label, url=url, emoji=get_emoji(emoji))
        row = [
            link("Game Link", _game_link(rec), "roblox"),
            link("Creator Dashboard", f"https://create.roblox.com/dashboard/creations/experiences/{uid}/overview", "roblox"),
        ]
        if rec.get("owner_discord_id"):
            row.append(link("Owner Discord", f"https://discord.com/users/{rec['owner_discord_id']}", "discord"))
        row.append(CloseSubmissionButton(uid))
        owner = (
            f"**Roblox Owner:** [{rec.get('owner_name') or 'Owner'}](https://www.roblox.com/users/{rec['owner_id']}/profile)"
            if rec.get("owner_id") else "**Roblox Owner:** unknown"
        )
        top = discord.ui.Container(
            discord.ui.TextDisplay(f"## 📥 {discord.utils.escape_markdown(rec['name'])}\n-# New game submission"),
            discord.ui.TextDisplay("\n".join([f"**Scout:** <@{rec['scout_id']}>", owner, f"**Deal:** {rec['deal']}", f"**Submitted:** <t:{rec['submitted_at']}:R>"])),
            discord.ui.MediaGallery(discord.MediaGalleryItem(f"attachment://{proof_name}", description="Proof")),
            discord.ui.Separator(spacing=discord.SeparatorSpacing.small),
            discord.ui.ActionRow(*row),
            accent_colour=discord.Colour(0x5865F2),
        )
        rest = list(self.children)
        self.clear_items()
        self.add_item(top)
        for item in rest:
            self.add_item(item)


class TranscriptView(discord.ui.LayoutView):
    """The 'Ticket Closed' card posted in #scout-transcripts, with the PDF attached."""

    def __init__(self, rec: Optional[dict], channel_name: str, closed_by, t: Transcript, reason: str):
        super().__init__()
        opened = int((t.opened_at or t.closed_at).timestamp())
        closed = int(t.closed_at.timestamp())
        ui = discord.ui
        top = f"## 🔒 #{discord.utils.escape_markdown(channel_name)}"
        if rec:
            top += f"\n**[{discord.utils.escape_markdown(rec['name'])}]({_game_link(rec)})**\n{rec['deal']}"
        people = f"**Scout** <@{rec['scout_id']}>\n" if rec else ""
        people += f"**Closed by** {closed_by.mention}\n**Reason** {reason}"
        span = _fmt_span(max(0, closed - opened))
        parts = [
            ui.TextDisplay(top), ui.Separator(), ui.TextDisplay(people),
            ui.TextDisplay(f"**Opened** <t:{opened}:f>\n**Closed** <t:{closed}:f> (<t:{closed}:R>)"),
            ui.TextDisplay(f"-# Open for {span} • {t.count:,} messages"),
        ]
        counts = sorted(t.authors.items(), key=lambda kv: (not kv[1][2], -kv[1][1]))  # staff first, then busiest
        if counts:
            rows = "\n".join(f"`{n:>3}` <@{uid}>" + (" • Staff" if staff else "") for uid, (_name, n, staff) in counts[:15])
            parts += [ui.Separator(), ui.TextDisplay(f"**Participants**\n{rows}")]
        if t.invites:
            links = "\n".join(f"<https://discord.gg/{c}>" for c in t.invites[:5])
            parts += [ui.Separator(), ui.TextDisplay(f"**Group chat invites**\n{links}")]
        parts += [ui.Separator(), ui.File(f"attachment://{t.filename}")]
        self.add_item(ui.Container(*parts, accent_colour=discord.Colour.blurple()))


async def create_ticket(interaction: discord.Interaction, uid: int, game_name: str) -> discord.TextChannel:
    guild = interaction.guild
    can_talk = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True, attach_files=True)
    overwrites = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        guild.me: discord.PermissionOverwrite(
            view_channel=True, send_messages=True, read_message_history=True, attach_files=True,
            embed_links=True, manage_channels=True, manage_messages=True,
        ),
        interaction.user: can_talk,
    }
    if (staff := guild.get_role(STAFF_ROLE_ID) if STAFF_ROLE_ID else None):
        overwrites[staff] = can_talk
    if (executive := guild.get_role(EXECUTIVE_ROLE_ID)):
        overwrites[executive] = can_talk
    if (admin := guild.get_member(ADMIN_ID) if ADMIN_ID else None):
        overwrites[admin] = can_talk
    name = re.sub(r"[^a-z0-9]+", "-", game_name.lower()).strip("-")[:90] or f"submission-{uid}"

    async def make(category):
        return await guild.create_text_channel(
            name=name, category=category, overwrites=overwrites, reason=f"Game submission by {interaction.user}",
            topic=f"Game submission • universe {uid} • scout {interaction.user.id}",
        )

    global _category_lock
    _category_lock = _category_lock or asyncio.Lock()
    async with _category_lock:  # one at a time, so two scouts can't both take the last free slot
        category = await pick_ticket_category(guild)
        try:
            return await make(category)
        except discord.HTTPException as e:
            if category is None or e.status != 400:
                raise
            return await make(await pick_ticket_category(guild, force_new=True))  # our count was out of date: it really is full


async def close_ticket(client, channel, closed_by):
    """Saves the transcript, then deletes the channel (only once the transcript reached the log channel or the
    scout's DMs). Returns (ok, message)."""
    if channel.id in _closing:
        return False, "This ticket is already being closed."
    _closing.add(channel.id)
    try:
        return await _close_ticket(client, channel, closed_by)
    finally:
        _closing.discard(channel.id)


async def _close_ticket(client, channel, closed_by):
    """A ticket can ALWAYS be closed. The transcript is best effort: if it can't be built or delivered the channel is
    still deleted (and the caller is told). The game is freed (database) only AFTER the channel is really gone, so it
    can never be submitted again while its ticket is still open."""
    rec = await db.submission_by_channel(channel.id)
    guild = channel.guild
    notes = []
    t = None
    try:
        t = await build_transcript(channel, closed_by, CLOSE_REASON, int(guild.filesize_limit * 0.9))
    except ValueError:
        notes.append("the transcript was too big for Discord's upload limit")
    except Exception as e:
        print(f"[tickets] transcript for #{channel.name} failed: {e!r}")
        notes.append("the transcript could not be built")

    if t is not None:
        def pdf() -> discord.File:  # a File can only be sent once, and we send to two places
            return discord.File(BytesIO(t.pdf), filename=t.filename)

        delivered = False
        if (log := find_transcript_channel(guild)) is None:
            print(f"[tickets] no channel named #{TRANSCRIPT_CHANNEL_NAME} found in {guild.name}")
        else:
            try:
                await log.send(view=TranscriptView(rec, channel.name, closed_by, t, CLOSE_REASON), files=[pdf()], allowed_mentions=discord.AllowedMentions.none())
                delivered = True
            except Exception as e:
                print(f"[tickets] couldn't post transcript to #{log.name}: {e!r}")
        if rec:
            try:
                await (await client.fetch_user(rec["scout_id"])).send(f"📄 Transcript of your submission **{rec['name']}**.", file=pdf())
                delivered = True
            except Exception:
                pass  # DMs closed: fine as long as the log channel got it
        if not delivered:
            notes.append(f"the transcript could not be delivered (no #{TRANSCRIPT_CHANNEL_NAME} channel I can post in, and the scout's DMs are closed)")

    try:
        await channel.delete(reason=f"Submission closed by {closed_by}")
    except discord.NotFound:
        pass  # already gone
    except discord.HTTPException as e:
        print(f"[tickets] couldn't delete #{channel.name}: {e!r}")
        return False, "I couldn't delete the channel (check my Manage Channels permission), so the submission is still open."
    if rec:  # only now is the ticket really closed: the game can be submitted again
        await db.close_submission(rec["uid"], closed_by.id)
    return True, "Closed." + (f" Note: {'; '.join(notes)}." if notes else "")


async def reconcile(bot):
    """Run once at startup: tickets whose channel was deleted while the bot was offline are closed in the database."""
    for t in await db.open_tickets():
        try:
            await bot.fetch_channel(t["channel_id"])
        except discord.NotFound:
            await db.close_submission(t["uid"], bot.user.id)
            print(f"[tickets] ticket channel {t['channel_id']} is gone: submission {t['uid']} closed")
        except discord.HTTPException:
            pass  # can't tell right now: leave it


async def _on_channel_delete(channel):
    """A ticket channel deleted by hand frees its game (a normal close frees it itself)."""
    if channel.id in _closing:
        return
    if (rec := await db.submission_by_channel(channel.id)) is not None:
        await db.close_submission(rec["uid"], 0)


# ============================================================ COMMANDS


async def wait_for_proof(interaction: discord.Interaction) -> Optional[discord.Attachment]:
    """The first image the scout sends in this channel, or None (they typed cancel, or took too long)."""
    def check(m: discord.Message) -> bool:
        if m.author.id != interaction.user.id or m.channel.id != interaction.channel_id:
            return False
        return m.content.strip().lower() == "cancel" or any(is_image(a) for a in m.attachments)

    try:
        msg = await interaction.client.wait_for("message", check=check, timeout=PROOF_TIMEOUT)
    except asyncio.TimeoutError:
        return None
    return next((a for a in msg.attachments if is_image(a)), None)


@app_commands.command(name="submit-game", description="Submit a game you scouted")
@app_commands.describe(
    link="Roblox game link",
    owner_id="The game owner's DISCORD user ID (17-20 digits; an @mention or discord.com/users/ link also works)",
    deal_type="What the owner is offering",
    proof="Screenshot of the stats. On phone, leave this out: I'll ask you to send it as a normal message",
    price_usd="Only for '$[Y] for X%': the price Y in USD",
    percent="Only for '$[Y] for X%': the percentage X",
)
@app_commands.choices(deal_type=[app_commands.Choice(name=label, value=key) for key, label in DEAL_LABELS.items()])
@app_commands.guild_only()
@scouts_only()
async def submit_game(
    interaction: discord.Interaction,
    link: str,
    owner_id: str,
    deal_type: app_commands.Choice[str],
    proof: Optional[discord.Attachment] = None,
    price_usd: Optional[app_commands.Range[int, 1, 100_000_000]] = None,
    percent: Optional[app_commands.Range[int, 1, 100]] = None,
):
    await interaction.response.defer(ephemeral=True)

    async def reply(text: str):
        await interaction.followup.send(text, ephemeral=True)

    # cheap input checks first
    if (owner_dc := parse_discord_id(owner_id)) is None:
        return await reply(discord_id_problem(owner_id))
    if proof is not None and not is_image(proof):
        return await reply("The proof must be an image (png, jpg, gif or webp).")
    key = deal_type.value
    if key == "revenue_share" and (price_usd is None or percent is None):
        return await reply("For **$[Y] for X%** you must also fill in `price_usd` and `percent`.")
    if key != "revenue_share" and (price_usd is not None or percent is not None):
        return await reply("`price_usd` and `percent` are only for the **$[Y] for X%** deal type.")

    try:
        data = await fetch_game_data(link, with_links=True, thumbs=THUMBNAILS)
    except GameStatsError as e:
        return await reply(str(e))
    game = data["game"]
    try:  # a well-formed id can still belong to nobody
        await interaction.client.fetch_user(owner_dc)
    except discord.NotFound:
        return await reply(f"No Discord account exists with the ID `{owner_dc}`. Double-check the Owner ID.")
    except discord.HTTPException:
        pass  # Discord hiccup: don't block the submission on it
    roblox_id, roblox_name = roblox_owner(data)

    uid = int(data["universe_id"])
    rec = {
        "uid": uid, "name": game["name"], "place_id": int(game["rootPlaceId"]), "owner_id": roblox_id,
        "owner_name": roblox_name, "owner_discord_id": owner_dc, "deal": deal_text(key, price_usd, percent),
        "scout_id": interaction.user.id, "submitted_at": int(time.time()),
    }
    if open_ticket := find_ticket(interaction.guild, uid):
        return await reply(f"⚠️ This game already has an open ticket: {open_ticket.mention}")
    if proof is None:
        await reply(f"📸 Now send your proof screenshot as a normal message in this channel (within {PROOF_TIMEOUT // 60} minutes), "
                    "or type `cancel`.")
        if (proof := await wait_for_proof(interaction)) is None:
            return await reply("No screenshot, so the game was NOT submitted. Run `/submit-game` again when you're ready.")
        rec["submitted_at"] = int(time.time())  # the wait must not count against the new submission
    existing = await db.begin_submission(rec)  # one atomic write: two scouts at once can't both get through
    if existing and existing["channel_id"] and existing["closed_at"] is None:
        try:  # the ticket was deleted while the bot missed it: it is not open any more, so the game is free
            await interaction.client.fetch_channel(existing["channel_id"])
        except discord.NotFound:
            await db.close_submission(uid, 0)
            existing = await db.begin_submission(rec)
        except discord.HTTPException:
            pass
    if existing:
        where = f" Ticket: <#{existing['channel_id']}>." if existing["channel_id"] else ""
        return await reply(f"⚠️ **{discord.utils.escape_markdown(existing['name'])}** was already submitted by <@{existing['scout_id']}> <t:{existing['submitted_at']}:R>.{where}")

    ticket = None  # open the ticket and post the card; if anything fails, undo everything
    try:
        ticket = await create_ticket(interaction, uid, game["name"])
        proof_file = await proof.to_file(filename=f"proof{safe_ext(proof.filename)}")
        view = SubmissionView(data, proof_file.filename, rec)
        message = await ticket.send(view=view, files=[proof_file], allowed_mentions=discord.AllowedMentions.none())
        view.stop()  # the Close button is handled by the DynamicItem, so the view needn't stay in memory
    except Exception as e:
        if ticket:
            try:
                await ticket.delete(reason="Submission failed")
            except discord.HTTPException:
                pass
        await db.abort_submission(uid)
        print(f"[tickets] opening ticket for {uid} failed: {e!r}")
        traceback.print_exc()
        why = f"{type(e).__name__}: {e}"[:300].replace("`", "'")
        return await reply(f"Couldn't open the ticket, so the game was NOT saved. Check my permissions or try again.\n```{why}```")

    await db.attach_ticket(uid, ticket.id)  # the game stays blocked for new submissions until the ticket closes
    try:
        await message.pin()
        await ticket.send(
            f"{interaction.user.mention}, please submit stats (log the game) with `/log`. Let's hope for GC and keep up the good work! ^ ^",
            allowed_mentions=discord.AllowedMentions(users=[interaction.user]),
        )
    except discord.HTTPException:
        pass  # nice-to-have only
    await reply(f"✅ Submitted **{discord.utils.escape_markdown(game['name'])}**. Your ticket: {ticket.mention}")


@app_commands.command(name="transcript", description="Get a transcript of this submission ticket")
@app_commands.guild_only()
async def transcript(interaction: discord.Interaction):
    rec = await db.submission_by_channel(interaction.channel_id)
    if rec is None:
        return await interaction.response.send_message("Use this inside a submission ticket.", ephemeral=True)
    if not can_manage(interaction.user, rec):
        return await interaction.response.send_message("Only the scout or staff can get the transcript.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    try:
        t = await build_transcript(interaction.channel, interaction.user, "Transcript requested (ticket still open)", int(interaction.guild.filesize_limit * 0.9))
    except ValueError:
        return await interaction.followup.send("That transcript is too big to upload to Discord.", ephemeral=True)
    except Exception as e:
        print(f"[tickets] /transcript failed: {e!r}")
        return await interaction.followup.send("Couldn't build the transcript.", ephemeral=True)
    await interaction.followup.send(f"📄 {t.count} messages saved.", file=discord.File(BytesIO(t.pdf), filename=t.filename), ephemeral=True)


async def _find_submission(text: str) -> Optional[dict]:
    """A stored submission from a Roblox link, universe id or place id."""
    text = text.strip()
    match = PLACE_RE.search(text)
    if not (place := match[1] if match else (text if text.isdigit() and len(text) <= 18 else None)):  # 18 digits fit SQLite
        return None
    if rec := await db.submission(place) or await db.submission_by_place(place):
        return rec
    try:  # maybe a different place of the same game: ask Roblox for its universe id
        data = await fetch_game_data(f"https://www.roblox.com/games/{place}")
    except GameStatsError:
        return None
    return await db.submission(data["universe_id"])


@app_commands.command(name="remove-game", description="Remove a game from the submission database (admin only)")
@app_commands.describe(game="Game link, universe ID or place ID (or pick from the list)")
@app_commands.guild_only()
@admin_only()
async def remove_game(interaction: discord.Interaction, game: str):
    await interaction.response.defer(ephemeral=True)
    if (rec := await _find_submission(game)) is None:
        return await interaction.followup.send("That game isn't in the submission database.", ephemeral=True)
    ticket_note = ""
    if rec["channel_id"]:  # its ticket is still open: save the transcript and close it first (nothing is removed if that fails)
        try:
            channel = interaction.client.get_channel(rec["channel_id"]) or await interaction.client.fetch_channel(rec["channel_id"])
        except discord.HTTPException:
            channel = None
        if channel is not None:
            ok, note = await close_ticket(interaction.client, channel, interaction.user)
            if not ok:
                return await interaction.followup.send(f"⚠️ {note} Nothing was removed.", ephemeral=True)
            ticket_note = "Its ticket was closed and the transcript saved. "
    await db.delete_submission(rec["uid"])
    await interaction.followup.send(
        f"🗑️ Removed **{rec['name']}** (submitted by <@{rec['scout_id']}>). {ticket_note}It can be submitted again.",
        ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
    )


@remove_game.autocomplete("game")
async def remove_game_autocomplete(interaction: discord.Interaction, current: str):
    if not is_admin(interaction.user.id):
        return []
    return [app_commands.Choice(name=f"{r['name']} ({r['uid']})"[:100], value=str(r["uid"])) for r in await db.find_submissions(current)]


# ---- /log: a game card with the scout's screenshots


def _merge_images(blobs: list) -> bytes:
    """Stitch images side by side with neon separators into one JPEG (runs in a thread)."""
    imgs = [Image.open(BytesIO(b)).convert("RGB") for b in blobs]
    height = min(im.height for im in imgs)
    imgs = [im if im.height == height else im.resize((max(1, round(im.width * height / im.height)), height), LANCZOS) for im in imgs]
    canvas = Image.new("RGB", (sum(im.width for im in imgs) + SEPARATOR_WIDTH * (len(imgs) - 1), height), (0, 0, 0))
    band = Image.new("RGB", (SEPARATOR_WIDTH, height), (0, 0, 0))  # black band with glowing white edges
    for cx in (22, SEPARATOR_WIDTH - 23):
        ImageDraw.Draw(band).rectangle([cx - 7, 0, cx + 7, height], fill=(255, 255, 255))
    band = ImageChops.lighter(band, band.filter(ImageFilter.GaussianBlur(12)))
    x = 0
    for i, im in enumerate(imgs):
        canvas.paste(im, (x, 0))
        x += im.width
        if i < len(imgs) - 1:
            canvas.paste(band, (x, 0))
            x += SEPARATOR_WIDTH
    if canvas.width > 4096:  # keep the file reasonable
        canvas = canvas.resize((4096, max(1, round(canvas.height * 4096 / canvas.width))), LANCZOS)
    out = BytesIO()
    canvas.save(out, "JPEG", quality=88)
    return out.getvalue()


async def build_game_log(data: dict, attachments: list):
    """(view, files) for ONE message. Discord allows 10 attachments per message, so beyond 10 images the last
    ones are stitched together in pairs (11 images -> 1 pair, 15 -> 5 pairs, 20 -> 10 pairs)."""
    attachments = attachments[:MAX_LOG_IMAGES]
    for att in attachments:
        if not is_image(att):
            raise GameStatsError(f"`{att.filename}` isn't an image.")
    extra = max(0, len(attachments) - MAX_FILES_PER_MESSAGE)
    keep = len(attachments) - 2 * extra
    singles, merge_src = attachments[:keep], attachments[keep:]

    async def single(i, att):
        return await att.to_file(filename=f"img{i}{safe_ext(att.filename)}")

    async def merged(i, pair):
        blobs = await asyncio.gather(*(a.read() for a in pair))
        try:
            return discord.File(BytesIO(await asyncio.to_thread(_merge_images, list(blobs))), filename=f"img{i}.jpg")
        except Exception as e:  # corrupt or oversized picture (decompression bomb)
            raise GameStatsError("I couldn't combine those images (one may be corrupt or too large).") from e

    files = list(await asyncio.gather(
        *(single(i, att) for i, att in enumerate(singles, 1)),
        *(merged(keep + p + 1, merge_src[j : j + 2]) for p, j in enumerate(range(0, len(merge_src), 2))),
    ))
    return GameView(data, [f.filename for f in files]), files


async def collect_images(interaction: discord.Interaction) -> list:
    """Waits for the command user to upload images in the channel. Keeps listening after EVERY upload; stops when
    they type done/skip, the idle timer runs out, or MAX_LOG_IMAGES is reached."""

    def check(m: discord.Message) -> bool:
        if m.author.id != interaction.user.id or m.channel.id != interaction.channel_id:
            return False
        return m.content.strip().lower() in FINISH_WORDS or any(is_image(a) for a in m.attachments)

    images, timeout = [], START_TIMEOUT
    deadline = time.monotonic() + TOTAL_COLLECT_SECONDS
    while len(images) < MAX_LOG_IMAGES:
        timeout = min(timeout, deadline - time.monotonic())
        if timeout <= 0:
            break
        try:
            msg = await interaction.client.wait_for("message", check=check, timeout=timeout)
        except asyncio.TimeoutError:
            break
        batch = [a for a in msg.attachments if is_image(a)]
        images.extend(batch)
        if not batch:  # they typed "skip" / "done"
            break
        timeout = IDLE_TIMEOUT
    return images[:MAX_LOG_IMAGES]


@app_commands.command(name="log", description="Log a Roblox game's stats with images")
@app_commands.describe(link="The Roblox game link")
@app_commands.checks.cooldown(1, 15.0)
async def log(interaction: discord.Interaction, link: str):
    await interaction.response.defer(ephemeral=True)
    try:
        data = await fetch_game_data(link, with_links=True)
    except GameStatsError as e:
        return await interaction.followup.send(str(e), ephemeral=True)
    await interaction.followup.send(
        f"📸 Send your images now in this channel (up to {MAX_LOG_IMAGES}).\n"
        f"Discord allows {MAX_FILES_PER_MESSAGE} per message, so send any extra in more messages.\n"
        f"Type `done` when you've sent everything (or `skip` for no images). "
        f"I wait {START_TIMEOUT}s for the first upload, then {IDLE_TIMEOUT}s after each one.",
        ephemeral=True,
    )
    images = await collect_images(interaction)
    try:
        view, files = await build_game_log(data, images)
    except GameStatsError as e:
        return await interaction.followup.send(str(e), ephemeral=True)
    try:
        await interaction.followup.send(view=view, files=files)
    except discord.HTTPException as e:
        print(f"[log] send failed: HTTP {e.status}, code {e.code}, {e.text}")
        return await interaction.followup.send(f"Couldn't post the log (Discord error {e.status}).\n```{(e.text or '')[:300]}```", ephemeral=True)
    await interaction.edit_original_response(content="Logged ✅")


def register(bot):
    bot.add_dynamic_items(CloseSubmissionButton)  # keeps Close buttons working after a restart
    bot.add_listener(_on_channel_delete, "on_guild_channel_delete")
    for cmd in (submit_game, remove_game, transcript, log):
        bot.tree.add_command(cmd)
