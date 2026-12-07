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


def safe_ext(filename: str, default: str = ".png") -> str:
    """Upload extension, only if it is a known image type (it ends up in attachment:// URLs)."""
    ext = os.path.splitext(filename or "")[1].lower()
    return ext if ext in IMAGE_EXTS else default


def is_image(att) -> bool:
    return (att.content_type or "").startswith("image/") or att.filename.lower().endswith(IMAGE_EXTS)


# ============================================================ TRANSCRIPT RENDERER
# Dark Discord look: round avatars, STAFF / BOT tags, timestamps, date dividers, reply previews, embed cards
# with a coloured bar, buttons, inline images and a "closed by" footer.
# Fonts: the first Inter / Roboto / Segoe UI / Arial / DejaVu / Liberation found is used. To force a look, put
# Inter-Regular.ttf and Inter-Bold.ttf in a "fonts" folder next to this file.

MAX_MESSAGES = 5000  # hard cap so a huge channel can't eat the bot's memory
MAX_IMAGES, MAX_EMOJIS = 250, 300  # downloads per transcript
WIDTH, PDF_PAGE_HEIGHT, PDF_DPI = 980, 2400, 110
HEADER_H, PAD, AVATAR = 64, 24, 44
BODY_X = PAD + AVATAR + 14
BODY_W = WIDTH - BODY_X - PAD
CARD_W = 700
IMG_MAX = (520, 380)
STACK_GAP = 5
GROUP_SECONDS = 7 * 60  # same author within this long = one group (no repeated name)
TWEMOJI = "https://cdn.jsdelivr.net/gh/jdecked/twemoji@15.1.0/assets/72x72/{code}.png"
CUSTOM_EMOJI = "https://cdn.discordapp.com/emojis/{id}.png?size=64"
ALLOWED_HOSTS = ("discordapp.com", "discordapp.net", "discord.com", "rbxcdn.com", "jsdelivr.net")  # a ticket message can't make the bot fetch anything else

BG, HEAD_BG, CARD_BG, LINE = (49, 51, 56), (43, 45, 49), (43, 45, 49), (63, 65, 71)
TEXT, WHITE, MUTED, LINK = (219, 222, 225), (255, 255, 255), (148, 155, 164), (0, 168, 252)
MENTION_BG, MENTION_FG, CODE_BG, BLURPLE = (61, 66, 112), (201, 205, 251), (30, 31, 34), (88, 101, 242)
BUTTON_COLORS = {"primary": BLURPLE, "secondary": (78, 80, 88), "success": (36, 128, 70), "danger": (218, 55, 60), "link": (78, 80, 88)}
AVATAR_COLORS = [BLURPLE, (87, 242, 135), (254, 231, 92), (235, 69, 158), (237, 66, 69)]

_FONT_FILES = {
    "regular": ["Inter-Regular.ttf", "Inter.ttf", "Roboto-Regular.ttf", "segoeui.ttf", "NotoSans-Regular.ttf", "Arial.ttf", "arial.ttf", "LiberationSans-Regular.ttf", "DejaVuSans.ttf", "Helvetica.ttc"],
    "bold": ["Inter-SemiBold.ttf", "Inter-Bold.ttf", "Roboto-Bold.ttf", "segoeuib.ttf", "NotoSans-Bold.ttf", "Arial Bold.ttf", "arialbd.ttf", "LiberationSans-Bold.ttf", "DejaVuSans-Bold.ttf"],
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
    (?P<custom><a?:\w+:(?P<eid>\d+)>)
   |(?P<mark>\x01(?P<mtxt>[^\x02]*)\x02)
   |(?P<bold>\*\*(?P<btxt>.+?)\*\*)
   |(?P<code>`(?P<ctxt>[^`\n]+)`)
   |(?P<link>\[(?P<ltxt>[^\]]+)\]\(https?://[^)\s]+\))
   |(?P<url>https?://[^\s<>]+)
   |(?P<every>@everyone|@here)
    """,
    re.X | re.S,
)


def twemoji_code(char: str) -> str:
    if "\u200d" not in char:
        char = char.replace("\ufe0f", "")
    return "-".join(f"{ord(c):x}" for c in char)


def _split_emoji(text: str) -> list:
    out, pos = [], 0
    for m in EMOJI_RE.finditer(text):
        if m.start() > pos:
            out.append(("t", text[pos : m.start()]))
        out.append(("emoji", twemoji_code(m.group(0))))
        pos = m.end()
    return out + ([("t", text[pos:])] if pos < len(text) else [])


def tokenize(line: str) -> list:
    """One line of Discord markdown -> [(kind, value)]: t, bold, code, link, mention, emoji."""
    out, pos = [], 0
    for m in TOKEN_RE.finditer(line):
        if m.start() > pos:
            out.extend(_split_emoji(line[pos : m.start()]))
        pos = m.end()
        if m["custom"]:
            out.append(("emoji", "c" + m["eid"]))
        elif m["mark"]:
            out.append(("mention", m["mtxt"]))
        elif m["bold"]:
            out.append(("bold", m["btxt"]))
        elif m["code"]:
            out.append(("code", m["ctxt"]))
        elif m["link"]:
            out.append(("link", m["ltxt"]))
        elif m["url"]:
            out.append(("link", m["url"].rstrip(".,;:!?)")))
        else:
            out.append(("mention", m["every"]))
    if pos < len(line):
        out.extend(_split_emoji(line[pos:]))
    return out


@dataclass
class Atom:
    kind: str  # text | space | code | mention | emoji
    text: str
    f: object
    color: tuple
    w: int
    size: int


def _line_style(line: str):
    """-> (size, bold, muted, text) for headings (#), small text (-#) and quotes (>)."""
    if m := re.match(r"^(#{1,3})\s+(.*)$", line):
        return {1: 30, 2: 25, 3: 22}[len(m[1])], True, False, m[2]
    if line.startswith("-# "):
        return 15, False, True, line[3:]
    return (20, False, False, line[2:]) if line.startswith("> ") else (20, False, False, line)


class TextBlock:
    """Wrapped, styled text. Built once (so its height is known), drawn later."""

    def __init__(self, markdown: str, width: int, assets: dict, color=TEXT, size=None, bold=False):
        self.assets, self.lines = assets, []  # lines: (line height, [(atom, x)])
        for raw in (markdown or "").split("\n"):
            lsize, lbold, muted, text = _line_style(raw)
            lsize = size or lsize
            self._wrap(self._atoms(tokenize(text), lsize, lbold or bold, MUTED if muted else color), width, int(lsize * 1.45))
        self.h = sum(lh for lh, _ in self.lines)

    def _atoms(self, tokens, size, bold, color) -> list:
        reg, bld = font("regular", size), font("bold", size)
        atoms = []
        for kind, value in tokens:
            if kind in ("t", "bold", "link"):
                f = bld if (kind == "bold" or bold) else reg
                c = LINK if kind == "link" else (WHITE if kind == "bold" else color)
                for part in re.findall(r"\s+|\S+", value):
                    atoms.append(Atom("space" if part.isspace() else "text", " " if part.isspace() else part, f, c, int(f.getlength(" " if part.isspace() else part)), size))
            elif kind == "code":
                f = font("mono", max(12, size - 2))
                atoms.append(Atom("code", value, f, TEXT, int(f.getlength(value)) + 10, size))
            elif kind == "mention":
                atoms.append(Atom("mention", value, bld, MENTION_FG, int(bld.getlength(value)) + 10, size))
            elif kind == "emoji" and ("e", value) in self.assets:
                atoms.append(Atom("emoji", value, None, color, size + 6, size))
        return atoms

    def _wrap(self, atoms, width, lh):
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
                        cur.append((Atom(a.kind, piece, a.f, a.color, int(a.f.getlength(piece)) + extra, a.size), 0))
                        rows.append(cur)
                        cur, piece = [], ""
                    piece += ch
                if piece:
                    x = int(a.f.getlength(piece)) + extra
                    cur.append((Atom(a.kind, piece, a.f, a.color, x, a.size), 0))
                continue
            cur.append((a, x))
            x += a.w
        trim()
        rows.append(cur)
        self.lines += [(lh, row) for row in rows]

    def draw(self, cv, x: int, y: int):
        for lh, row in self.lines:
            base = y + int(lh * 0.74)
            for a, dx in row:
                ax = x + dx
                if a.kind in ("text", "space"):
                    cv.d.text((ax, base), a.text, font=a.f, fill=a.color, anchor="ls")
                elif a.kind in ("code", "mention"):
                    cv.d.rounded_rectangle((ax, base - a.size, ax + a.w, base + 6), 4, fill=CODE_BG if a.kind == "code" else MENTION_BG)
                    cv.d.text((ax + 5, base), a.text, font=a.f, fill=a.color, anchor="ls")
                elif (im := self.assets.get(("e", a.text))) is not None:
                    s = a.size + 2
                    small = im.resize((s, s), LANCZOS)
                    cv.img.paste(small, (ax + 2, base - s + 3), small)
            y += lh


# ---- drawing helpers


def _flat(im, bg) -> Image.Image:
    """RGBA picture -> RGB on a solid background."""
    if im.mode != "RGBA":
        return im.convert("RGB")
    base = Image.new("RGB", im.size, bg)
    base.paste(im, mask=im.split()[3])
    return base


def _paste_rounded(cv, im, x, y, radius=8, bg=BG):
    im = _flat(im, bg)
    mask = Image.new("L", im.size, 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, im.width - 1, im.height - 1), radius, fill=255)
    cv.img.paste(im, (x, y), mask)


def _draw_avatar(cv, assets, url, name, uid, x, y, size):
    big = Image.new("L", (size * 4, size * 4), 0)
    ImageDraw.Draw(big).ellipse((0, 0, size * 4 - 1, size * 4 - 1), fill=255)
    mask = big.resize((size, size), LANCZOS)
    if (im := assets.get(("a", url)) if url else None) is not None:
        face = _flat(im, BG).resize((size, size), LANCZOS)
    else:
        face = Image.new("RGB", (size, size), AVATAR_COLORS[(uid or 0) % len(AVATAR_COLORS)])
        ImageDraw.Draw(face).text((size / 2, size / 2), (name or "?")[:1].upper(), font=font("bold", int(size * 0.5)), fill=WHITE, anchor="mm")
    cv.img.paste(face, (x, y), mask)


def _fmt_dt(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%d/%m/%Y, %H:%M:%S")


def _fmt_size(n: float) -> str:
    for unit in ("B", "KB", "MB"):
        if n < 1024:
            return f"{n:.0f} B" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


# ---- page elements


class ImageBlock:
    def __init__(self, im, bg):
        self.im, self.bg = im, bg
        im.thumbnail(IMG_MAX, LANCZOS)
        self.w, self.h = im.size

    def draw(self, cv, x, y):
        _paste_rounded(cv, self.im, x, y, 8, self.bg)


class FileBlock:
    """Files and videos (which can't be decoded here) as a small file chip."""

    def __init__(self, name, size):
        self.text = f"{name if len(name) < 46 else name[:43] + '...'}  ({_fmt_size(size)})"
        self.f = font("regular", 18)
        self.w, self.h = int(self.f.getlength(self.text)) + 52, 46

    def draw(self, cv, x, y):
        cv.d.rounded_rectangle((x, y, x + self.w, y + self.h), 8, fill=CARD_BG, outline=LINE)
        cv.d.rounded_rectangle((x + 14, y + 10, x + 32, y + 36), 3, outline=MUTED, width=2)
        cv.d.text((x + 42, y + self.h // 2), self.text, font=self.f, fill=LINK, anchor="lm")


class ButtonRow:
    def __init__(self, buttons: list, width: int, assets):
        self.rows, x, f = [[]], 0, font("bold", 17)
        for label, style, emoji in buttons:
            em = assets.get(("e", emoji)) if emoji else None
            w = int(f.getlength(label)) + 32 + (26 if em is not None else 0)
            if x + w > width and self.rows[-1]:
                self.rows.append([])
                x = 0
            self.rows[-1].append((label, style, em, w, x))
            x += w + 10
        self.h = len(self.rows) * 46 - 8 if buttons else 0

    def draw(self, cv, x, y):
        f = font("bold", 17)
        for row in self.rows:
            for label, style, em, w, dx in row:
                bx, tx = x + dx, x + dx + 16
                cv.d.rounded_rectangle((bx, y, bx + w, y + 38), 8, fill=BUTTON_COLORS.get(style, BUTTON_COLORS["secondary"]))
                if em is not None:
                    icon = em.resize((20, 20), LANCZOS)
                    cv.img.paste(icon, (tx, y + 9), icon)
                    tx += 26
                cv.d.text((tx, y + 19), label, font=f, fill=WHITE, anchor="lm")
            y += 46


class Card:
    """An embed / Components V2 container: coloured bar on the left, text, fields, pictures."""

    def __init__(self, spec: dict, assets):
        self.color = tuple(spec["color"]) if spec.get("color") else (30, 31, 34)
        thumb = assets.get(("i", spec["thumb"])) if spec.get("thumb") else None
        self.thumb = thumb.copy() if thumb is not None else None
        if self.thumb is not None:
            self.thumb.thumbnail((72, 72), LANCZOS)
        text_w = CARD_W - 32 - (88 if self.thumb is not None else 0)
        self.parts = []
        if spec.get("author"):
            self.parts.append(TextBlock(spec["author"], text_w, assets, color=WHITE, size=17, bold=True))
        if spec.get("title"):
            self.parts.append(TextBlock(spec["title"], text_w, assets, color=WHITE, bold=True))
        if spec.get("text"):
            self.parts.append(TextBlock(spec["text"], text_w, assets))
        for name, value in spec.get("fields", []):
            self.parts.append(TextBlock(name, text_w, assets, color=WHITE, bold=True))
            if value:
                self.parts.append(TextBlock(value, text_w, assets))
        for url in spec.get("images", []):
            if (im := assets.get(("i", url))) is not None:
                self.parts.append(ImageBlock(im.copy(), CARD_BG))
        if spec.get("footer"):
            self.parts.append(TextBlock(spec["footer"], text_w, assets, color=MUTED, size=15))
        text_h = sum(p.h for p in self.parts) + 6 * max(0, len(self.parts) - 1)
        self.h, self.w = max(text_h, self.thumb.height if self.thumb is not None else 0) + 24, CARD_W
        self.buttons = ButtonRow(spec.get("buttons", []), CARD_W, assets)

    def draw(self, cv, x, y):
        cv.d.rounded_rectangle((x, y, x + self.w, y + self.h - 1), 6, fill=CARD_BG)
        cv.d.rounded_rectangle((x, y, x + 5, y + self.h - 1), 3, fill=self.color)
        cy = y + 12
        for p in self.parts:
            p.draw(cv, x + 18, cy)
            cy += p.h + 6
        if self.thumb is not None:
            _paste_rounded(cv, self.thumb, x + self.w - 14 - self.thumb.width, y + 12, 8, CARD_BG)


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
        y = (44 if date_label else 0) + (4 if grouped else 16)
        self.reply = None
        if m.get("reply") and not self.system:
            self.reply_y, self.reply = y, m["reply"]
            y += 28
        self.header_y = y
        body = []
        if self.system:
            body.append(TextBlock(f"-# {m['content']}", BODY_W, assets))
            y += 2
        else:
            y += 0 if grouped else 28
            if m.get("content"):
                body.append(TextBlock(m["content"], BODY_W, assets))
            for att in m.get("attachments", []):
                im = assets.get(("i", att["url"])) if att["kind"] == "image" else None
                body.append(ImageBlock(im.copy(), BG) if im is not None else FileBlock(att["name"], att["size"]))
            for spec in m.get("cards", []):
                card = Card(spec, assets)
                body += [card, card.buttons]
            if m.get("buttons"):
                body.append(ButtonRow(m["buttons"], CARD_W, assets))
        self.body, self.body_y = Stack(body), y
        self.h = y + self.body.h + 2

    def draw(self, cv, _x0: int, y: int):
        m = self.m
        if self.date_label:
            ly = y + 22
            cv.d.line((PAD, ly, WIDTH - PAD, ly), fill=LINE, width=1)
            f = font("bold", 15)
            tw = int(f.getlength(self.date_label))
            cv.d.rectangle((WIDTH // 2 - tw // 2 - 12, ly - 12, WIDTH // 2 + tw // 2 + 12, ly + 12), fill=BG)
            cv.d.text((WIDTH // 2, ly), self.date_label, font=f, fill=MUTED, anchor="mm")
        if self.reply:
            ry, sx, x = y + self.reply_y + 13, PAD + AVATAR // 2, BODY_X
            cv.d.line((sx, ry + 15, sx, ry + 2), fill=MUTED, width=2)
            cv.d.line((sx, ry + 2, sx + 22, ry + 2), fill=MUTED, width=2)
            if self.reply.get("name") is not None:
                _draw_avatar(cv, self.assets, self.reply.get("avatar"), self.reply["name"], 0, x, ry - 7, 20)
                f, name = font("bold", 16), "@" + self.reply["name"]
                cv.d.text((x + 26, ry + 3), name, font=f, fill=MUTED, anchor="lm")
                x += 26 + int(f.getlength(name)) + 8
            f, text = font("regular", 16), self.reply.get("text") or ""
            if f.getlength(text) > WIDTH - PAD - x:
                while text and f.getlength(text + "...") > WIDTH - PAD - x:
                    text = text[:-1]
                text += "..."
            cv.d.text((x, ry + 3), text, font=f, fill=MUTED, anchor="lm")
        if self.system:
            cv.d.text((PAD + AVATAR // 2, y + self.body_y + 12), ">", font=font("bold", 18), fill=MUTED, anchor="mm")
        elif not self.grouped:
            hy = y + self.header_y
            _draw_avatar(cv, self.assets, m.get("avatar"), m["author"], m.get("author_id"), PAD, hy + 2, AVATAR)
            f = font("bold", 21)
            cv.d.text((BODY_X, hy + 14), m["author"], font=f, fill=WHITE, anchor="lm")
            x = BODY_X + int(f.getlength(m["author"])) + 8
            for tag in m.get("tags", []):
                tf = font("bold", 12)
                tw = int(tf.getlength(tag)) + 12
                cv.d.rounded_rectangle((x, hy + 4, x + tw, hy + 23), 4, fill=BLURPLE)
                cv.d.text((x + tw // 2, hy + 14), tag, font=tf, fill=WHITE, anchor="mm")
                x += tw + 8
            cv.d.text((x + 2, hy + 15), _fmt_dt(m["ts"]), font=font("regular", 15), fill=MUTED, anchor="lm")
        self.body.draw(cv, BODY_X, y + self.body_y)


class FooterItem:
    """'Closed by' card at the very end."""

    def __init__(self, closed_by: str, reason: str, when: datetime, assets):
        md = f"🔒  **Closed by:** {MARK_L}@{closed_by}{MARK_R}\n**Reason:** {reason}\n-# Transcript generated at: {_fmt_dt(when)} UTC"
        self.text = TextBlock(md, WIDTH - 2 * PAD - 48, assets)
        self.h = self.text.h + 44

    def draw(self, cv, _x0, y):
        cv.d.rounded_rectangle((PAD, y + 12, WIDTH - PAD, y + self.h - 12), 8, fill=CARD_BG)
        self.text.draw(cv, PAD + 22, y + 24)


# ---- pages and the PDF


class Canvas:
    def __init__(self, w, h):
        self.img = Image.new("RGB", (w, h), BG)
        self.d = ImageDraw.Draw(self.img)


def _paginate(items: list, max_h: int) -> list:
    pages, cur, h = [], [], 0
    for it in items:
        if cur and h + it.h > max_h:
            pages.append(cur)
            cur, h = [], 0
        cur.append(it)
        h += it.h
    return pages + [cur]


def _render_pages(pages: list, channel_name: str, count: int, scale: float) -> list:
    out = []
    for n, page in enumerate(pages, 1):
        cv = Canvas(WIDTH, HEADER_H + sum(it.h for it in page) + 20)
        cv.d.rectangle((0, 0, WIDTH, HEADER_H), fill=HEAD_BG)
        cv.d.line((0, HEADER_H, WIDTH, HEADER_H), fill=(30, 31, 34), width=2)
        cv.d.text((PAD, HEADER_H // 2), "#", font=font("bold", 28), fill=MUTED, anchor="lm")
        cv.d.text((PAD + 24, HEADER_H // 2), channel_name, font=font("bold", 24), fill=WHITE, anchor="lm")
        cv.d.text((WIDTH - PAD, HEADER_H // 2), f"{count} messages  •  page {n}/{len(pages)}  •  times in UTC", font=font("regular", 15), fill=MUTED, anchor="rm")
        y = HEADER_H + 4
        for it in page:
            it.draw(cv, 0, y)
            y += it.h
        im = cv.img
        out.append(im.resize((int(im.width * scale), int(im.height * scale)), LANCZOS) if scale < 1 else im)
    return out


def make_pdf(pages: list) -> bytes:
    """Tiny PDF writer: one JPEG per page [(jpeg_bytes, width_px, height_px)]. No extra library needed."""
    objs = [b"", b""]  # 1 = catalog, 2 = page tree (filled in below)
    kids = []
    for jpg, w, h in pages:
        wp, hp = round(w * 72 / PDF_DPI, 2), round(h * 72 / PDF_DPI, 2)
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
            return datetime.fromtimestamp(int(m[1]), timezone.utc).strftime("%d/%m/%Y, %H:%M")
        except (OverflowError, OSError, ValueError):  # <t:99999999999999999> from a troll
            return m[0]

    def resolve(text: str) -> str:
        text = (text or "").replace(MARK_L, "").replace(MARK_R, "")
        text = re.sub(r"<@!?(\d+)>", user, text)
        text = re.sub(r"<@&(\d+)>", role, text)
        text = re.sub(r"<#(\d+)>", chan, text)
        return re.sub(r"<t:(-?\d+)(?::[a-zA-Z])?>", stamp, text)

    return resolve


_DEFAULT_TYPES = {getattr(discord.MessageType, n, None) for n in ("default", "reply", "chat_input_command", "context_menu_command")}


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
        "avatar": str(author.display_avatar.with_size(64).url), "content": "", "attachments": [], "cards": [],
        "buttons": [], "reply": None, "system": is_system, "bot": bool(author.bot), "staff": is_staff,
        "tags": (["BOT"] if author.bot else []) + (["STAFF"] if is_staff and not author.bot else []),
    }
    if is_system:
        m["content"] = resolve(getattr(message, "system_content", "") or "")
        return m if m["content"] else None
    m["content"] = resolve(message.content or "")

    ref = getattr(message, "reference", None)
    if ref is not None:
        target = getattr(ref, "resolved", None) or getattr(ref, "cached_message", None)
        if isinstance(target, discord.Message):
            snippet = target.content or ("Click to see attachment" if target.attachments else "(message)")
            m["reply"] = {
                "name": target.author.display_name, "avatar": str(target.author.display_avatar.with_size(32).url),
                "text": re.sub(r"\s+", " ", resolve(snippet)).replace(MARK_L, "").replace(MARK_R, "")[:100],
            }
        else:
            m["reply"] = {"name": None, "text": "Original message was deleted"}

    attach_names = {a.filename for a in message.attachments}
    for att in message.attachments:
        ctype = (att.content_type or "").lower()
        kind = "image" if ctype.startswith("image/") and "svg" not in ctype else "file"
        m["attachments"].append({"name": att.filename, "url": att.url, "kind": kind, "size": att.size or 0})

    for comp in message.components or []:
        try:
            texts, images, thumb, buttons = [], [], None, []
            for n in _walk(comp):
                nname = type(n).__name__.lower()
                if "textdisplay" in nname and getattr(n, "content", None):
                    texts.append(resolve(n.content))
                elif "thumbnail" in nname:
                    thumb = _media_url(n) or thumb
                elif "mediagallery" in nname:
                    images += [u for u in map(_media_url, getattr(n, "items", None) or []) if u]
                elif nname == "button":
                    label = getattr(n, "label", None) or ""
                    emoji = _btn_emoji(getattr(n, "emoji", None))
                    if label or emoji:
                        buttons.append((label, getattr(getattr(n, "style", None), "name", "secondary"), emoji))
            # pictures attached to this same message are drawn from the attachments instead
            images = [u for u in images if os.path.basename(urlparse(u).path) not in attach_names]
            if "container" in type(comp).__name__.lower():
                card = {
                    "color": _colour(getattr(comp, "accent_colour", None) or getattr(comp, "accent_color", None)),
                    "text": "\n\n".join(texts), "images": images, "thumb": thumb, "buttons": buttons,
                }
                if card["text"] or images or buttons:
                    m["cards"].append(card)
            else:
                if texts:
                    m["content"] = (m["content"] + "\n" if m["content"] else "") + "\n".join(texts)
                m["buttons"].extend(buttons)
        except Exception as e:  # a strange component must never break the whole transcript
            print(f"[transcript] skipped a component: {e!r}")

    for e in message.embeds or []:
        if getattr(e, "type", "rich") == "rich":
            m["cards"].append({
                "color": _colour(e.color), "author": resolve(e.author.name) if e.author and e.author.name else None,
                "title": resolve(e.title) if e.title else None, "text": resolve(e.description) if e.description else None,
                "fields": [(resolve(f.name), resolve(f.value)) for f in e.fields],
                "footer": resolve(e.footer.text) if e.footer and e.footer.text else None,
                "images": [u for u in ((e.image.proxy_url or e.image.url) if e.image else None,) if u],
                "thumb": (e.thumbnail.proxy_url or e.thumbnail.url) if e.thumbnail else None, "buttons": [],
            })
    return m if (m["content"] or m["attachments"] or m["cards"] or m["buttons"]) else None


def _needs(msgs, extra_emoji=()) -> dict:
    """Everything that has to be downloaded: key -> url."""
    need, images, text = {}, [], []
    for m in msgs:
        need[("a", m["avatar"])] = m["avatar"]
        if m.get("reply") and m["reply"].get("avatar"):
            need[("a", m["reply"]["avatar"])] = m["reply"]["avatar"]
            text.append(m["reply"].get("text") or "")
        images += [a["url"] for a in m["attachments"] if a["kind"] == "image"]
        text.append(m["content"])
        for c in m["cards"]:
            images += c.get("images", []) + ([c["thumb"]] if c.get("thumb") else [])
            text += [c.get("text") or "", c.get("title") or "", c.get("author") or "", c.get("footer") or ""]
            text += [f"{n} {v}" for n, v in c.get("fields", [])]
    for url in list(dict.fromkeys(images))[:MAX_IMAGES]:
        need[("i", url)] = url
    blob = "\n".join(text)
    codes = set(extra_emoji) | {twemoji_code(x) for x in EMOJI_RE.findall(blob)} | {"c" + i for i in re.findall(r"<a?:\w+:(\d+)>", blob)}
    for m in msgs:
        codes.update(e for _l, _s, e in m["buttons"] + [b for c in m["cards"] for b in c["buttons"]] if e)
    for code in sorted(codes)[:MAX_EMOJIS]:
        need[("e", code)] = CUSTOM_EMOJI.format(id=code[1:]) if code.startswith("c") else TWEMOJI.format(code=code)
    return need


def _decode(data: bytes, key) -> Optional[Image.Image]:
    try:
        im = Image.open(io.BytesIO(data))
        im.load()
        im = im.convert("RGBA")
        im.thumbnail((96, 96) if key[0] in ("a", "e") else (IMG_MAX[0] * 2, IMG_MAX[1] * 2), LANCZOS)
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


# ---- the result


@dataclass
class Transcript:
    pdf: bytes
    filename: str
    count: int  # rendered messages
    opened_at: Optional[datetime]
    closed_at: datetime
    authors: dict = field(default_factory=dict)  # author id -> (name, message count, is staff)


def _build_items(msgs, assets) -> list:
    items, prev, prev_day = [], None, None
    for m in msgs:
        day = m["ts"].astimezone(timezone.utc).date()
        label = f"{day.day} {day:%B %Y}" if day != prev_day else None
        grouped = bool(
            prev and not label and not m["system"] and not prev["system"] and not m["reply"]
            and prev["author_id"] == m["author_id"] and (m["ts"] - prev["ts"]).total_seconds() < GROUP_SECONDS
        )
        items.append(MessageItem(m, grouped, label, assets))
        prev, prev_day = m, day
    return items


def _render_pdf(msgs, assets, channel_name, closed_by, reason, size_limit) -> bytes:
    items = _build_items(msgs, assets) + [FooterItem(closed_by, reason, datetime.now(timezone.utc), assets)]
    pages, pdf = _paginate(items, PDF_PAGE_HEIGHT), b""
    for scale, quality in ((1.0, 85), (1.0, 68), (0.8, 65), (0.65, 55)):  # shrink until Discord accepts it
        jpegs = []
        for im in _render_pages(pages, channel_name, len(msgs), scale):
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=quality, subsampling=0, optimize=True)
            jpegs.append((buf.getvalue(), im.width, im.height))
        pdf = make_pdf(jpegs)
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
    assets = await _fetch_assets(_needs(msgs, extra_emoji=("1f512",)))  # 1f512 = the lock in the footer
    name = getattr(channel, "name", "ticket")
    pdf = await asyncio.to_thread(_render_pdf, msgs, assets, name, getattr(closed_by, "display_name", None) or "unknown", reason, size_limit)
    if len(pdf) > size_limit:
        raise ValueError("transcript is too big for Discord's upload limit")
    counts = Counter(m["author_id"] for m in msgs if not m["bot"] and not m["system"])
    authors = {}
    for m in msgs:
        if m["author_id"] in counts and m["author_id"] not in authors:
            authors[m["author_id"]] = (m["author"], counts[m["author_id"]], m["staff"])
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "-", name).strip("-") or "ticket"
    return Transcript(pdf, f"transcript-{safe}.pdf", len(msgs), msgs[0]["ts"] if msgs else None, datetime.now(timezone.utc), authors)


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
        rec = await db.submission(self.uid)
        if rec is None or rec["channel_id"] != interaction.channel_id:
            return await interaction.followup.send("This submission is no longer open.", ephemeral=True)
        if not can_manage(interaction.user, rec):
            return await interaction.followup.send("Only the scout who submitted this, or staff, can close it.", ephemeral=True)
        await interaction.followup.send(
            "Close this submission? A transcript is saved first, then the channel is deleted.", view=ConfirmClose(self.uid), ephemeral=True
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        await _report_error(interaction, error, "Something went wrong closing this submission. Check the bot console.")


class ConfirmClose(discord.ui.View):
    def __init__(self, uid: int):
        super().__init__(timeout=60)
        self.uid = uid

    async def on_error(self, interaction: discord.Interaction, error: Exception, item) -> None:
        await _report_error(interaction, error, "Something went wrong. Check the bot console.")

    @discord.ui.button(label="Yes, close it", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stop()
        rec = await db.submission(self.uid)
        if rec is None or rec["channel_id"] != interaction.channel_id or not can_manage(interaction.user, rec):
            return await interaction.response.edit_message(content="This submission can't be closed from here.", view=None)
        await interaction.response.edit_message(content="🔒 Saving the transcript and closing...", view=None)
        try:
            await interaction.channel.send(
                f"🔒 Submission closed by {interaction.user.mention}. Saving the transcript...", allowed_mentions=discord.AllowedMentions.none()
            )
        except discord.HTTPException:
            pass
        ok, note = await close_ticket(interaction.client, interaction.channel, interaction.user, self.uid)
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
            f"**Roblox Owner:** [{discord.utils.escape_markdown(rec.get('owner_name') or 'Owner')}](https://www.roblox.com/users/{rec['owner_id']}/profile)"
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
        lines = ["## 🧾 Ticket Closed", f"**Ticket Name**\n{discord.utils.escape_markdown(channel_name)}"]
        if rec:
            lines.append(f"**Ticket Author**\n<@{rec['scout_id']}>")
        lines += [f"**Closed By**\n{closed_by.mention}", f"**Open Date**\n<t:{opened}:f>", f"**Close Date**\n<t:{int(t.closed_at.timestamp())}:f>"]
        if rec:
            lines.append(f"**Game**\n{discord.utils.escape_markdown(rec['name'])} • {rec['deal']}\n{_game_link(rec)}")
        lines.append(f"**Ticket Close Reason**\n{reason}")
        counts = sorted(t.authors.items(), key=lambda kv: (not kv[1][2], -kv[1][1]))  # staff first, then busiest
        if counts:
            lines.append(f"**Message Count** ({t.count} total)\n" + "\n".join(f"[ {n} ] - <@{uid}>" for uid, (_name, n, _staff) in counts[:15]))
        self.add_item(discord.ui.Container(
            discord.ui.TextDisplay("\n".join(lines)), discord.ui.File(f"attachment://{t.filename}"), accent_colour=discord.Colour(0xF1C40F)
        ))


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


async def close_ticket(client, channel, closed_by, uid: Optional[int]):
    """Saves the transcript, then deletes the channel (only once the transcript reached the log channel or the
    scout's DMs). Returns (ok, message)."""
    if channel.id in _closing:
        return False, "This ticket is already being closed."
    _closing.add(channel.id)
    try:
        return await _close_ticket(client, channel, closed_by, uid)
    finally:
        _closing.discard(channel.id)


async def _close_ticket(client, channel, closed_by, uid: Optional[int]):
    """A ticket can ALWAYS be closed. The transcript is best effort: if it can't be built or delivered the channel is
    still deleted (and the caller is told). The game is freed (database) only AFTER the channel is really gone, so it
    can never be submitted again while its ticket is still open."""
    rec = await db.submission(uid) if uid else None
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
    if uid:  # only now is the ticket really closed: the game can be submitted again
        await db.close_submission(uid, closed_by.id)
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


@app_commands.command(name="submit-game", description="Submit a game you scouted")
@app_commands.describe(
    link="Roblox game link",
    owner_id="The game owner's DISCORD user ID (17-20 digits; an @mention or discord.com/users/ link also works)",
    deal_type="What the owner is offering",
    proof="Screenshot proof of the stats",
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
    proof: discord.Attachment,
    price_usd: Optional[app_commands.Range[int, 1, 100_000_000]] = None,
    percent: Optional[app_commands.Range[int, 1, 100]] = None,
):
    await interaction.response.defer(ephemeral=True)

    async def reply(text: str):
        await interaction.followup.send(text, ephemeral=True)

    # cheap input checks first
    if (owner_dc := parse_discord_id(owner_id)) is None:
        return await reply(discord_id_problem(owner_id))
    if not is_image(proof):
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
        return await reply("Couldn't open the ticket, so the game was NOT saved. Check my permissions or try again.")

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
            ok, note = await close_ticket(interaction.client, channel, interaction.user, rec["uid"])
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
