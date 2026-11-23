"""Ticket transcripts: turns a channel's history into a Discord-looking PDF (or very tall PNG images).

Nothing is hosted and nothing is written to disk: the pages are drawn in memory with Pillow and
the finished file is uploaded straight into Discord (the transcript channel / the scout's DMs).

The look follows a "Ticket King" style transcript: dark chat, round avatars, STAFF / BOT tags,
timestamps, date dividers, reply previews, embed cards with a coloured bar, buttons, inline
images and a "ticket closed" footer.

Fonts: the first match of Inter / Roboto / Segoe UI / Arial / DejaVu / Liberation found on the
machine is used. To force a look, drop Inter-Regular.ttf, Inter-Bold.ttf (and optionally a mono
font) into a "fonts" folder next to this file.
"""

import asyncio
import io
import os
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import lru_cache
from typing import Optional
from urllib.parse import urlparse

import aiohttp
import discord
from PIL import Image, ImageDraw, ImageFont

Image.MAX_IMAGE_PIXELS = 40_000_000  # refuse decompression bombs

# ------------------------------------------------------------------ config

MAX_MESSAGES = 5000  # hard cap so a huge channel can't eat the bot's memory
MAX_IMAGES = 250  # most inline pictures downloaded per transcript
WIDTH = 980  # page width in pixels
PDF_PAGE_HEIGHT = 2400  # pages are cut between messages once they pass this height
IMAGE_PART_HEIGHT = 7000  # in "image" mode each PNG is cut between messages at about this height
PDF_DPI = 110  # only decides how big the PDF pages look when opened
HEADER_H = 64
PAD = 24
AVATAR = 44
BODY_X = PAD + AVATAR + 14
BODY_W = WIDTH - BODY_X - PAD
CARD_W = 700  # embed / card width
IMG_MAX = (520, 380)  # inline pictures are shown at most this big
STACK_GAP = 5
GROUP_SECONDS = 7 * 60  # same author within this long = one group (no repeated name)

TWEMOJI = "https://cdn.jsdelivr.net/gh/jdecked/twemoji@15.1.0/assets/72x72/{code}.png"
CUSTOM_EMOJI = "https://cdn.discordapp.com/emojis/{id}.png?size=64"
MAX_EMOJIS = 300  # distinct emoji downloaded per transcript
# Only these hosts are ever fetched (a ticket message can't make the bot request internal addresses).
ALLOWED_HOSTS = ("discordapp.com", "discordapp.net", "discord.com", "rbxcdn.com", "jsdelivr.net")


def _allowed_url(url: str) -> bool:
    try:
        u = urlparse(url)
    except ValueError:
        return False
    host = (u.hostname or "").lower()
    return u.scheme == "https" and any(host == h or host.endswith("." + h) for h in ALLOWED_HOSTS)

# colours (Discord dark theme)
BG = (49, 51, 56)
HEAD_BG = (43, 45, 49)
CARD_BG = (43, 45, 49)
LINE = (63, 65, 71)
TEXT = (219, 222, 225)
WHITE = (255, 255, 255)
MUTED = (148, 155, 164)
LINK = (0, 168, 252)
MENTION_BG = (61, 66, 112)
MENTION_FG = (201, 205, 251)
CODE_BG = (30, 31, 34)
BLURPLE = (88, 101, 242)
BUTTON_COLORS = {
    "primary": (88, 101, 242),
    "secondary": (78, 80, 88),
    "success": (36, 128, 70),
    "danger": (218, 55, 60),
    "link": (78, 80, 88),
}
AVATAR_COLORS = [(88, 101, 242), (87, 242, 135), (254, 231, 92), (235, 69, 158), (237, 66, 69)]

# ------------------------------------------------------------------- fonts

_FONT_FILES = {
    "regular": [
        "Inter-Regular.ttf", "Inter-Regular.otf", "Inter.ttf", "Roboto-Regular.ttf", "segoeui.ttf",
        "NotoSans-Regular.ttf", "Arial.ttf", "arial.ttf", "LiberationSans-Regular.ttf", "DejaVuSans.ttf",
        "Helvetica.ttc",
    ],
    "bold": [
        "Inter-SemiBold.ttf", "Inter-SemiBold.otf", "Inter-Bold.ttf", "Inter-Bold.otf", "Roboto-Bold.ttf",
        "segoeuib.ttf", "NotoSans-Bold.ttf", "Arial Bold.ttf", "arialbd.ttf", "LiberationSans-Bold.ttf",
        "DejaVuSans-Bold.ttf",
    ],
    "mono": [
        "JetBrainsMono-Regular.ttf", "DejaVuSansMono.ttf", "consola.ttf", "Menlo.ttc",
        "LiberationMono-Regular.ttf", "Courier New.ttf", "cour.ttf",
    ],
}
_FONT_DIRS = [
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts"),
    "/usr/share/fonts", "/usr/local/share/fonts", "/Library/Fonts", "/System/Library/Fonts",
    os.path.expanduser("~/.fonts"), os.path.expanduser("~/Library/Fonts"), r"C:\Windows\Fonts",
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
        path = index.get(name.lower())
        if path:
            try:
                return ImageFont.truetype(path, size)
            except OSError:
                continue
    try:
        return ImageFont.load_default(size)
    except TypeError:  # very old Pillow
        return ImageFont.load_default()


def _resample():
    return getattr(Image, "Resampling", Image).LANCZOS


# ---------------------------------------------------------- text and emoji

MARK_L, MARK_R = "\x01", "\x02"  # wraps a resolved @mention / #channel so it can be drawn as a chip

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
    if pos < len(text):
        out.append(("t", text[pos:]))
    return out


def tokenize(line: str) -> list:
    """One line of Discord markdown -> [(kind, value)]: t, bold, code, link, mention, emoji."""
    out, pos = [], 0
    for m in TOKEN_RE.finditer(line):
        if m.start() > pos:
            out.extend(_split_emoji(line[pos : m.start()]))
        pos = m.end()
        if m.group("custom"):
            out.append(("emoji", "c" + m.group("eid")))
        elif m.group("mark"):
            out.append(("mention", m.group("mtxt")))
        elif m.group("bold"):
            out.append(("bold", m.group("btxt")))
        elif m.group("code"):
            out.append(("code", m.group("ctxt")))
        elif m.group("link"):
            out.append(("link", m.group("ltxt")))
        elif m.group("url"):
            out.append(("link", m.group("url").rstrip(".,;:!?)")))
        else:
            out.append(("mention", m.group("every")))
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
    m = re.match(r"^(#{1,3})\s+(.*)$", line)
    if m:
        return {1: 30, 2: 25, 3: 22}[len(m.group(1))], True, False, m.group(2)
    if line.startswith("-# "):
        return 15, False, True, line[3:]
    if line.startswith("> "):
        return 20, False, False, line[2:]
    return 20, False, False, line


class TextBlock:
    """Wrapped, styled text. Built once (so its height is known), drawn later."""

    def __init__(self, markdown: str, width: int, assets, color=TEXT, size=None, bold=False):
        self.assets = assets
        self.lines = []  # (line height, [(atom, x)])
        for raw in (markdown or "").split("\n"):
            lsize, lbold, muted, text = _line_style(raw)
            if size:
                lsize = size
            atoms = self._atoms(tokenize(text), lsize, lbold or bold, MUTED if muted else color)
            self._wrap(atoms, width, int(lsize * 1.45))
        self.h = sum(lh for lh, _ in self.lines)

    def _atoms(self, tokens, size, bold, color) -> list:
        reg, bld = font("regular", size), font("bold", size)
        atoms = []
        for kind, value in tokens:
            if kind in ("t", "bold", "link"):
                f = bld if (kind == "bold" or bold) else reg
                c = LINK if kind == "link" else (WHITE if kind == "bold" else color)
                for part in re.findall(r"\s+|\S+", value):
                    if part.isspace():
                        atoms.append(Atom("space", " ", f, c, int(f.getlength(" ")), size))
                    else:
                        atoms.append(Atom("text", part, f, c, int(f.getlength(part)), size))
            elif kind == "code":
                f = font("mono", max(12, size - 2))
                atoms.append(Atom("code", value, f, TEXT, int(f.getlength(value)) + 10, size))
            elif kind == "mention":
                atoms.append(Atom("mention", value, bld, MENTION_FG, int(bld.getlength(value)) + 10, size))
            elif kind == "emoji":
                if self.assets.get(("e", value)) is not None:
                    atoms.append(Atom("emoji", value, None, color, size + 6, size))
        return atoms

    def _wrap(self, atoms, width, lh):
        cur, x = [], 0
        rows = []
        for a in atoms:
            if a.kind == "space":
                if cur:
                    cur.append((a, x))
                    x += a.w
                continue
            if x + a.w > width and cur:
                while cur and cur[-1][0].kind == "space":
                    cur.pop()
                rows.append(cur)
                cur, x = [], 0
            if a.w > width and a.kind in ("text", "code"):  # one huge word: break it up
                extra = 10 if a.kind == "code" else 0
                piece = ""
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
        while cur and cur[-1][0].kind == "space":
            cur.pop()
        rows.append(cur)
        for row in rows:
            self.lines.append((lh, row))

    def draw(self, cv, x: int, y: int):
        for lh, row in self.lines:
            base = y + int(lh * 0.74)
            for a, dx in row:
                ax = x + dx
                if a.kind in ("text", "space"):
                    cv.d.text((ax, base), a.text, font=a.f, fill=a.color, anchor="ls")
                elif a.kind == "code":
                    cv.d.rounded_rectangle((ax, base - a.size, ax + a.w, base + 6), 4, fill=CODE_BG)
                    cv.d.text((ax + 5, base), a.text, font=a.f, fill=a.color, anchor="ls")
                elif a.kind == "mention":
                    cv.d.rounded_rectangle((ax, base - a.size, ax + a.w, base + 6), 4, fill=MENTION_BG)
                    cv.d.text((ax + 5, base), a.text, font=a.f, fill=a.color, anchor="ls")
                elif a.kind == "emoji":
                    im = self.assets.get(("e", a.text))
                    if im is not None:
                        s = a.size + 2
                        small = im.resize((s, s), _resample())
                        cv.img.paste(small, (ax + 2, base - s + 3), small)
            y += lh


# ----------------------------------------------------------- small drawing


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
    im = assets.get(("a", url)) if url else None
    big = Image.new("L", (size * 4, size * 4), 0)
    ImageDraw.Draw(big).ellipse((0, 0, size * 4 - 1, size * 4 - 1), fill=255)
    mask = big.resize((size, size), _resample())
    if im is not None:
        face = _flat(im, BG).resize((size, size), _resample())
    else:
        face = Image.new("RGB", (size, size), AVATAR_COLORS[(uid or 0) % len(AVATAR_COLORS)])
        letter = (name or "?")[:1].upper()
        ImageDraw.Draw(face).text((size / 2, size / 2), letter, font=font("bold", int(size * 0.5)), fill=WHITE, anchor="mm")
    cv.img.paste(face, (x, y), mask)


def _fmt_dt(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%d/%m/%Y, %H:%M:%S")


def _fmt_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


# ------------------------------------------------------------ page elements


class ImageBlock:
    def __init__(self, im, bg):
        self.im = im
        self.bg = bg
        self.im.thumbnail(IMG_MAX, _resample())
        self.h = self.im.height
        self.w = self.im.width

    def draw(self, cv, x, y):
        _paste_rounded(cv, self.im, x, y, 8, self.bg)


class VideoBlock:
    """Videos can't be decoded here, so they get a play-button box (like a video player)."""

    def __init__(self, name):
        self.name = name
        self.w, self.h = 460, 260

    def draw(self, cv, x, y):
        cv.d.rounded_rectangle((x, y, x + self.w, y + self.h), 8, fill=CODE_BG)
        cx, cy = x + self.w // 2, y + self.h // 2 - 12
        cv.d.ellipse((cx - 34, cy - 34, cx + 34, cy + 34), fill=WHITE)
        cv.d.polygon([(cx - 10, cy - 16), (cx - 10, cy + 16), (cx + 18, cy)], fill=CODE_BG)
        label = self.name if len(self.name) < 44 else self.name[:41] + "..."
        cv.d.text((x + self.w // 2, y + self.h - 34), label, font=font("regular", 16), fill=MUTED, anchor="mm")


class FileBlock:
    def __init__(self, name, size):
        label = name if len(name) < 46 else name[:43] + "..."
        self.text = f"{label}  ({_fmt_size(size)})"
        self.f = font("regular", 18)
        self.w = int(self.f.getlength(self.text)) + 52
        self.h = 46

    def draw(self, cv, x, y):
        cv.d.rounded_rectangle((x, y, x + self.w, y + self.h), 8, fill=CARD_BG, outline=LINE)
        cv.d.rounded_rectangle((x + 14, y + 10, x + 32, y + 36), 3, outline=MUTED, width=2)
        cv.d.text((x + 42, y + self.h // 2), self.text, font=self.f, fill=LINK, anchor="lm")


class ButtonRow:
    def __init__(self, buttons: list, width: int, assets):
        self.assets = assets
        self.rows = [[]]
        f = font("bold", 17)
        x = 0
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
                bx = x + dx
                cv.d.rounded_rectangle((bx, y, bx + w, y + 38), 8, fill=BUTTON_COLORS.get(style, BUTTON_COLORS["secondary"]))
                tx = bx + 16
                if em is not None:
                    icon = em.resize((20, 20), _resample())
                    cv.img.paste(icon, (tx, y + 9), icon)
                    tx += 26
                cv.d.text((tx, y + 19), label, font=f, fill=WHITE, anchor="lm")
            y += 46


class Card:
    """An embed / Components V2 container: coloured bar on the left, text, fields, pictures."""

    def __init__(self, spec: dict, assets):
        inner_w = CARD_W - 4 - 28
        self.color = tuple(spec["color"]) if spec.get("color") else (30, 31, 34)
        self.assets = assets
        thumb = assets.get(("i", spec["thumb"])) if spec.get("thumb") else None
        self.thumb = thumb.copy() if thumb is not None else None
        if self.thumb is not None:
            self.thumb.thumbnail((72, 72), _resample())
        text_w = inner_w - (88 if self.thumb is not None else 0)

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
            im = assets.get(("i", url))
            if im is not None:
                self.parts.append(ImageBlock(im.copy(), CARD_BG))
        if spec.get("footer"):
            self.parts.append(TextBlock(spec["footer"], text_w, assets, color=MUTED, size=15))
        text_h = sum(p.h for p in self.parts) + 6 * max(0, len(self.parts) - 1)
        self.h = max(text_h, self.thumb.height if self.thumb is not None else 0) + 24
        self.w = CARD_W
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
        self.parts = []
        y = 0
        for el in elements:
            if getattr(el, "h", 0) <= 0:
                continue
            self.parts.append((y, el))
            y += el.h + STACK_GAP
        self.h = max(0, y - STACK_GAP)

    def draw(self, cv, x, y):
        for dy, el in self.parts:
            el.draw(cv, x, y + dy)


class MessageItem:
    def __init__(self, m: dict, grouped: bool, date_label, assets):
        self.m = m
        self.assets = assets
        self.grouped = grouped
        self.date_label = date_label
        self.system = m.get("system")
        y = 44 if date_label else 0
        y += 4 if grouped else 16
        self.reply = None
        if m.get("reply") and not self.system:
            self.reply_y = y
            self.reply = m["reply"]
            y += 28
        self.header_y = y
        body = []
        if self.system:
            body.append(TextBlock(f"-# {m['content']}", BODY_W, assets))
            y += 2
        else:
            if not grouped:
                y += 28
            if m.get("content"):
                body.append(TextBlock(m["content"], BODY_W, assets))
            for att in m.get("attachments", []):
                im = assets.get(("i", att["url"])) if att["kind"] == "image" else None
                if im is not None:
                    body.append(ImageBlock(im.copy(), BG))
                elif att["kind"] == "video":
                    body.append(VideoBlock(att["name"]))
                else:
                    body.append(FileBlock(att["name"], att["size"]))
            for spec in m.get("cards", []):
                card = Card(spec, assets)
                body.append(card)
                body.append(card.buttons)
            if m.get("buttons"):
                body.append(ButtonRow(m["buttons"], CARD_W, assets))
        self.body = Stack(body)
        self.body_y = y
        self.h = y + self.body.h + 2

    def draw(self, cv, x0: int, y: int):
        m = self.m
        if self.date_label:
            ly = y + 22
            cv.d.line((PAD, ly, WIDTH - PAD, ly), fill=LINE, width=1)
            f = font("bold", 15)
            tw = int(f.getlength(self.date_label))
            cv.d.rectangle((WIDTH // 2 - tw // 2 - 12, ly - 12, WIDTH // 2 + tw // 2 + 12, ly + 12), fill=BG)
            cv.d.text((WIDTH // 2, ly), self.date_label, font=f, fill=MUTED, anchor="mm")
        if self.reply:
            ry = y + self.reply_y + 13
            sx = PAD + AVATAR // 2
            cv.d.line((sx, ry + 15, sx, ry + 2), fill=MUTED, width=2)
            cv.d.line((sx, ry + 2, sx + 22, ry + 2), fill=MUTED, width=2)
            x = BODY_X
            if self.reply.get("name") is not None:
                _draw_avatar(cv, self.assets, self.reply.get("avatar"), self.reply["name"], 0, x, ry - 7, 20)
                x += 26
                name = "@" + self.reply["name"]
                f = font("bold", 16)
                cv.d.text((x, ry + 3), name, font=f, fill=MUTED, anchor="lm")
                x += int(f.getlength(name)) + 8
            text = self.reply.get("text") or ""
            f = font("regular", 16)
            room = WIDTH - PAD - x
            if f.getlength(text) > room:
                while text and f.getlength(text + "...") > room:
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
    """'Closed by' card at the very end (like the Ticket King footer)."""

    def __init__(self, closed_by: str, reason: str, when: datetime, assets):
        md = (
            f"🔒  **Closed by:** {MARK_L}@{closed_by}{MARK_R}\n**Reason:** {reason}\n"
            f"-# Transcript generated at: {_fmt_dt(when)} UTC"
        )
        self.text = TextBlock(md, WIDTH - 2 * PAD - 48, assets)
        self.h = self.text.h + 44

    def draw(self, cv, x0, y):
        cv.d.rounded_rectangle((PAD, y + 12, WIDTH - PAD, y + self.h - 12), 8, fill=CARD_BG)
        self.text.draw(cv, PAD + 22, y + 24)


# --------------------------------------------------------------- the pages


class Canvas:
    def __init__(self, w, h):
        self.img = Image.new("RGB", (w, h), BG)
        self.d = ImageDraw.Draw(self.img)


def _draw_header(cv, channel_name: str, subtitle: str):
    cv.d.rectangle((0, 0, WIDTH, HEADER_H), fill=HEAD_BG)
    cv.d.line((0, HEADER_H, WIDTH, HEADER_H), fill=(30, 31, 34), width=2)
    cv.d.text((PAD, HEADER_H // 2), "#", font=font("bold", 28), fill=MUTED, anchor="lm")
    cv.d.text((PAD + 24, HEADER_H // 2), channel_name, font=font("bold", 24), fill=WHITE, anchor="lm")
    cv.d.text((WIDTH - PAD, HEADER_H // 2), subtitle, font=font("regular", 15), fill=MUTED, anchor="rm")


def _paginate(items: list, max_h: int) -> list:
    pages, cur, h = [], [], 0
    for it in items:
        if cur and h + it.h > max_h:
            pages.append(cur)
            cur, h = [], 0
        cur.append(it)
        h += it.h
    pages.append(cur)
    return pages


def _render_pages(pages: list, channel_name: str, count: int, scale: float) -> list:
    out = []
    for n, page in enumerate(pages, 1):
        cv = Canvas(WIDTH, HEADER_H + sum(it.h for it in page) + 20)
        _draw_header(cv, channel_name, f"{count} messages  •  page {n}/{len(pages)}  •  times in UTC")
        y = HEADER_H + 4
        for it in page:
            it.draw(cv, 0, y)
            y += it.h
        im = cv.img
        if scale < 1:
            im = im.resize((int(im.width * scale), int(im.height * scale)), _resample())
        out.append(im)
    return out


# --------------------------------------------------------------- PDF writer


def _jpeg(im, quality: int) -> bytes:
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=quality, subsampling=0, optimize=True)
    return buf.getvalue()


def make_pdf(pages: list) -> bytes:
    """Tiny PDF writer: one JPEG per page [(jpeg_bytes, width_px, height_px)]. No extra library needed."""
    objs = [b"", b""]  # 1 = catalog, 2 = page tree (filled in below)
    kids = []
    for jpg, w, h in pages:
        wp, hp = round(w * 72 / PDF_DPI, 2), round(h * 72 / PDF_DPI, 2)
        page_no = len(objs) + 1
        content = f"q {wp} 0 0 {hp} 0 0 cm /Im0 Do Q".encode()
        objs.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {wp} {hp}] /Contents {page_no + 1} 0 R "
            f"/Resources << /XObject << /Im0 {page_no + 2} 0 R >> >> >>".encode()
        )
        objs.append(f"<< /Length {len(content)} >>\nstream\n".encode() + content + b"\nendstream")
        objs.append(
            f"<< /Type /XObject /Subtype /Image /Width {w} /Height {h} /ColorSpace /DeviceRGB "
            f"/BitsPerComponent 8 /Filter /DCTDecode /Length {len(jpg)} >>\nstream\n".encode()
            + jpg
            + b"\nendstream"
        )
        kids.append(page_no)
    objs[0] = b"<< /Type /Catalog /Pages 2 0 R >>"
    objs[1] = f"<< /Type /Pages /Kids [{' '.join(f'{k} 0 R' for k in kids)}] /Count {len(kids)} >>".encode()

    out = io.BytesIO()
    out.write(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for i, data in enumerate(objs, 1):
        offsets.append(out.tell())
        out.write(f"{i} 0 obj\n".encode() + data + b"\nendobj\n")
    xref = out.tell()
    out.write(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode())
    for off in offsets:
        out.write(f"{off:010d} 00000 n \n".encode())
    out.write(f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return out.getvalue()


# ------------------------------------------------------- reading a channel


def _colour(c):
    """discord.Colour / int / None -> (r, g, b) or None."""
    if c is None:
        return None
    v = getattr(c, "value", c)
    if not isinstance(v, int) or v == 0:
        return None
    return ((v >> 16) & 255, (v >> 8) & 255, v & 255)


def _walk(component):
    yield component
    for attr in ("children", "components", "items"):
        for child in getattr(component, attr, None) or []:
            yield from _walk(child)
    acc = getattr(component, "accessory", None)
    if acc is not None:
        yield from _walk(acc)


def _btn_emoji(e):
    if e is None:
        return None
    if getattr(e, "id", None):
        return "c" + str(e.id)
    name = getattr(e, "name", None)
    return twemoji_code(name) if name else None


def _media_url(item):
    media = getattr(item, "media", item)
    return getattr(media, "url", None) or getattr(media, "proxy_url", None)


def _resolver(guild, mentions):
    names = {u.id: u.display_name for u in mentions or []}

    def user(m):
        uid = int(m.group(1))
        name = names.get(uid)
        if name is None and guild is not None:
            member = guild.get_member(uid)
            name = member.display_name if member else None
        return f"{MARK_L}@{name or uid}{MARK_R}"

    def role(m):
        r = guild.get_role(int(m.group(1))) if guild is not None else None
        return f"{MARK_L}@{r.name if r else 'role'}{MARK_R}"

    def chan(m):
        c = guild.get_channel(int(m.group(1))) if guild is not None else None
        return f"{MARK_L}#{c.name if c else 'channel'}{MARK_R}"

    def stamp(m):
        try:
            return datetime.fromtimestamp(int(m.group(1)), timezone.utc).strftime("%d/%m/%Y, %H:%M")
        except (OverflowError, OSError, ValueError):  # <t:99999999999999999> from a troll
            return m.group(0)

    def resolve(text: str) -> str:
        text = (text or "").replace(MARK_L, "").replace(MARK_R, "")
        text = re.sub(r"<@!?(\d+)>", user, text)
        text = re.sub(r"<@&(\d+)>", role, text)
        text = re.sub(r"<#(\d+)>", chan, text)
        return re.sub(r"<t:(-?\d+)(?::[a-zA-Z])?>", stamp, text)

    return resolve


def _button_spec(c):
    style = getattr(getattr(c, "style", None), "name", "secondary")
    label = getattr(c, "label", None) or ""
    emoji = _btn_emoji(getattr(c, "emoji", None))
    if not label and not emoji:
        return None
    return (label, style, emoji)


def extract_message(message, guild, staff_role_id: int = 0, admin_id: int = 0):
    """discord.Message -> plain dict the renderer understands (None if there is nothing to show)."""
    resolve = _resolver(guild, getattr(message, "mentions", None))
    author = message.author
    default_types = {
        getattr(discord.MessageType, n, None) for n in ("default", "reply", "chat_input_command", "context_menu_command")
    }
    is_system = message.type not in default_types
    m = {
        "id": message.id,
        "ts": message.created_at,
        "author_id": author.id,
        "author": author.display_name,
        "avatar": str(author.display_avatar.with_size(64).url),
        "tags": [],
        "content": "",
        "attachments": [],
        "cards": [],
        "buttons": [],
        "reply": None,
        "system": is_system,
        "bot": bool(author.bot),
    }
    if author.bot:
        m["tags"].append("BOT")
    is_staff = bool(admin_id and author.id == admin_id)
    if staff_role_id and hasattr(author, "get_role") and author.get_role(staff_role_id):
        is_staff = True
    if is_staff and not author.bot:
        m["tags"].append("STAFF")
    m["staff"] = is_staff

    if is_system:
        m["content"] = resolve(getattr(message, "system_content", "") or "")
        return m if m["content"] else None
    m["content"] = resolve(message.content or "")

    ref = getattr(message, "reference", None)
    if ref is not None:
        target = getattr(ref, "resolved", None) or getattr(ref, "cached_message", None)
        if isinstance(target, discord.Message):
            snippet = target.content or ("Click to see attachment" if target.attachments else "(message)")
            clean = re.sub(r"\s+", " ", resolve(snippet)).replace(MARK_L, "").replace(MARK_R, "")
            m["reply"] = {
                "name": target.author.display_name,
                "avatar": str(target.author.display_avatar.with_size(32).url),
                "text": clean[:100],
            }
        else:
            m["reply"] = {"name": None, "text": "Original message was deleted"}

    attach_names = {a.filename for a in message.attachments}
    for att in message.attachments:
        ctype = (att.content_type or "").lower()
        if ctype.startswith("image/") and "svg" not in ctype:
            kind = "image"
        elif ctype.startswith("video/"):
            kind = "video"
        else:
            kind = "file"
        m["attachments"].append({"name": att.filename, "url": att.url, "kind": kind, "size": att.size or 0})

    for comp in message.components or []:
        cname = type(comp).__name__.lower()
        try:
            texts, images, thumb, buttons = [], [], None, []
            for n in _walk(comp):
                nname = type(n).__name__.lower()
                if "textdisplay" in nname and getattr(n, "content", None):
                    texts.append(resolve(n.content))
                elif "thumbnail" in nname:
                    thumb = _media_url(n) or thumb
                elif "mediagallery" in nname:
                    for item in getattr(n, "items", None) or []:
                        url = _media_url(item)
                        if url:
                            images.append(url)
                elif nname == "button":
                    spec = _button_spec(n)
                    if spec:
                        buttons.append(spec)
            # pictures that were attached to this same message are drawn from the attachments instead
            images = [u for u in images if os.path.basename(urlparse(u).path) not in attach_names]
            if "container" in cname:
                card = {
                    "color": _colour(getattr(comp, "accent_colour", None) or getattr(comp, "accent_color", None)),
                    "text": "\n\n".join(texts),
                    "images": images,
                    "thumb": thumb,
                    "buttons": buttons,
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
        if getattr(e, "type", "rich") != "rich":
            continue
        m["cards"].append(
            {
                "color": _colour(e.color),
                "author": resolve(e.author.name) if e.author and e.author.name else None,
                "title": resolve(e.title) if e.title else None,
                "text": resolve(e.description) if e.description else None,
                "fields": [(resolve(f.name), resolve(f.value)) for f in e.fields],
                "footer": resolve(e.footer.text) if e.footer and e.footer.text else None,
                "images": [u for u in ((e.image.proxy_url or e.image.url) if e.image else None,) if u],
                "thumb": (e.thumbnail.proxy_url or e.thumbnail.url) if e.thumbnail else None,
                "buttons": [],
            }
        )

    if not (m["content"] or m["attachments"] or m["cards"] or m["buttons"]):
        return None
    return m


def _all_text(msgs) -> str:
    parts = []
    for m in msgs:
        parts.append(m["content"])
        for c in m["cards"]:
            parts += [c.get("text") or "", c.get("title") or "", c.get("author") or "", c.get("footer") or ""]
            parts += [f"{n} {v}" for n, v in c.get("fields", [])]
        if m.get("reply"):
            parts.append(m["reply"].get("text") or "")
    return "\n".join(parts)


def _needs(msgs, extra_emoji=()) -> dict:
    """Everything that has to be downloaded: key -> url."""
    need, images = {}, []
    for m in msgs:
        need[("a", m["avatar"])] = m["avatar"]
        if m.get("reply") and m["reply"].get("avatar"):
            need[("a", m["reply"]["avatar"])] = m["reply"]["avatar"]
        images += [a["url"] for a in m["attachments"] if a["kind"] == "image"]
        for c in m["cards"]:
            images += c.get("images", []) + ([c["thumb"]] if c.get("thumb") else [])
    for url in list(dict.fromkeys(images))[:MAX_IMAGES]:
        need[("i", url)] = url
    text = _all_text(msgs)
    codes = set(extra_emoji)
    codes.update(twemoji_code(x) for x in EMOJI_RE.findall(text))
    codes.update("c" + i for i in re.findall(r"<a?:\w+:(\d+)>", text))
    for m in msgs:
        for _label, _style, e in m["buttons"] + [b for c in m["cards"] for b in c["buttons"]]:
            if e:
                codes.add(e)
    for code in sorted(codes)[:MAX_EMOJIS]:
        url = CUSTOM_EMOJI.format(id=code[1:]) if code.startswith("c") else TWEMOJI.format(code=code)
        need[("e", code)] = url
    return need


class Assets:
    def __init__(self):
        self.images = {}

    def get(self, key):
        return self.images.get(key)


def _decode(data: bytes, key) -> Optional[Image.Image]:
    try:
        im = Image.open(io.BytesIO(data))
        im.load()
        im = im.convert("RGBA")
        limit = (96, 96) if key[0] in ("a", "e") else (IMG_MAX[0] * 2, IMG_MAX[1] * 2)
        im.thumbnail(limit, _resample())
        return im
    except Exception:
        return None


async def _fetch_assets(need: dict) -> Assets:
    assets = Assets()
    if not need:
        return assets
    sem = asyncio.Semaphore(12)
    limit = 12_000_000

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
    for key, data in results:
        if data:
            assets.images[key] = await asyncio.to_thread(_decode, data, key)
    return assets


# ------------------------------------------------------------ the result


@dataclass
class Transcript:
    files: list  # [(filename, bytes)]
    count: int  # rendered messages
    kind: str  # "pdf" or "image"
    opened_at: Optional[datetime]
    closed_at: datetime
    authors: dict = field(default_factory=dict)  # author id -> (name, message count, is staff)


def _build_items(msgs, assets) -> list:
    items, prev, prev_day = [], None, None
    for m in msgs:
        day = m["ts"].astimezone(timezone.utc).date()
        label = f"{day.day} {day:%B %Y}" if day != prev_day else None
        grouped = bool(
            prev
            and not label
            and not m["system"]
            and not prev["system"]
            and not m["reply"]
            and prev["author_id"] == m["author_id"]
            and (m["ts"] - prev["ts"]).total_seconds() < GROUP_SECONDS
        )
        items.append(MessageItem(m, grouped, label, assets))
        prev, prev_day = m, day
    return items


def _render_all(msgs, assets, channel_name, closed_by, reason, fmt, size_limit) -> list:
    closed_at = datetime.now(timezone.utc)
    items = _build_items(msgs, assets)
    items.append(FooterItem(closed_by, reason, closed_at, assets))
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "-", channel_name).strip("-") or "ticket"

    if fmt == "image":
        pages = _paginate(items, IMAGE_PART_HEIGHT)
        files = []
        for scale, quality in ((1.0, 0), (0.85, 85), (0.7, 75), (0.55, 65)):  # PNG first, then smaller JPEGs
            ims = _render_pages(pages, channel_name, len(msgs), scale)
            files = []
            for i, im in enumerate(ims, 1):
                buf = io.BytesIO()
                if quality:
                    im.save(buf, "JPEG", quality=quality, optimize=True)
                else:
                    im.save(buf, "PNG", optimize=True)
                files.append((f"transcript-{safe}-{i}.{'jpg' if quality else 'png'}", buf.getvalue()))
            if sum(len(d) for _, d in files) <= size_limit:
                break
        return files

    pages = _paginate(items, PDF_PAGE_HEIGHT)
    pdf = b""
    for scale, quality in ((1.0, 85), (1.0, 68), (0.8, 65), (0.65, 55)):  # shrink until Discord accepts it
        ims = _render_pages(pages, channel_name, len(msgs), scale)
        pdf = make_pdf([(_jpeg(im, quality), im.width, im.height) for im in ims])
        if len(pdf) <= size_limit:
            break
    return [(f"transcript-{safe}.pdf", pdf)]


async def build_transcript(
    channel,
    *,
    staff_role_id: int = 0,
    admin_id: int = 0,
    closed_by=None,
    reason: str = "Submission closed",
    fmt: str = "pdf",
    size_limit: int = 8 * 1024 * 1024,
) -> Transcript:
    """Reads the whole channel and returns the transcript as PDF file(s) or tall image(s).
    Raises ValueError if it can't be made small enough for Discord's upload limit."""
    guild = getattr(channel, "guild", None)
    msgs = []
    async for message in channel.history(limit=MAX_MESSAGES, oldest_first=True):
        try:
            m = extract_message(message, guild, staff_role_id, admin_id)
        except Exception as e:  # one odd message must never stop a ticket from closing
            print(f"[transcript] skipped message {message.id}: {e!r}")
            continue
        if m:
            msgs.append(m)

    closer_name = getattr(closed_by, "display_name", None) or "unknown"
    assets = await _fetch_assets(_needs(msgs, extra_emoji=("1f512",)))  # 1f512 = the lock in the footer

    name = getattr(channel, "name", "ticket")
    files = await asyncio.to_thread(_render_all, msgs, assets, name, closer_name, reason, fmt, size_limit)
    if sum(len(d) for _, d in files) > size_limit:
        raise ValueError("transcript is too big for Discord's upload limit")

    counts = Counter(m["author_id"] for m in msgs if not m["bot"] and not m["system"])
    authors = {}
    for m in msgs:
        if m["author_id"] in counts and m["author_id"] not in authors:
            authors[m["author_id"]] = (m["author"], counts[m["author_id"]], m["staff"])
    return Transcript(
        files=files,
        count=len(msgs),
        kind=fmt,
        opened_at=msgs[0]["ts"] if msgs else None,
        closed_at=datetime.now(timezone.utc),
        authors=authors,
    )
