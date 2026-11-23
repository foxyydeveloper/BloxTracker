"""Ticket transcripts: turns a channel's history into one self-contained, dark-themed HTML file."""

import html
import re
from datetime import datetime, timezone

import discord

CSS = """
body{background:#1e1f22;color:#dbdee1;font-family:'gg sans',Segoe UI,Helvetica,Arial,sans-serif;margin:0;padding:24px}
.head{border-bottom:1px solid #3f4147;padding-bottom:12px;margin-bottom:16px}
.head h1{margin:0 0 4px;font-size:22px;color:#fff}.head p{margin:0;color:#949ba4;font-size:13px}
.msg{display:flex;gap:12px;padding:6px 0}.av{width:40px;height:40px;border-radius:50%;flex:none;background:#5865f2}
.who{font-weight:600;color:#fff}.bot{background:#5865f2;color:#fff;font-size:10px;padding:1px 5px;border-radius:4px;margin-left:6px}
.time{color:#949ba4;font-size:12px;margin-left:8px}.body{line-height:1.45;word-break:break-word}
.card{border-left:4px solid #5865f2;background:#2b2d31;border-radius:4px;padding:8px 12px;margin-top:4px}
.att{margin-top:4px}.att img{max-width:420px;max-height:320px;border-radius:6px;display:block;margin-top:4px}
a{color:#00a8fc;text-decoration:none}code{background:#2b2d31;padding:1px 4px;border-radius:4px}
"""


MAX_MESSAGES = 5000  # hard cap so a huge channel can't eat the bot's memory


def _flatten(component) -> list:
    """All text inside a Components V2 tree (containers, sections, text displays...)."""
    out = []
    text = getattr(component, "content", None)
    if isinstance(text, str) and text:
        out.append(text)
    for attr in ("children", "components"):
        for child in getattr(component, attr, None) or []:
            out.extend(_flatten(child))
    accessory = getattr(component, "accessory", None)
    if accessory is not None:
        out.extend(_flatten(accessory))
    return out


def _fmt(text: str, guild) -> str:
    """Escapes the text, then applies the bits of Discord markdown that matter in a log."""
    text = html.escape(text or "")

    def mention(m):
        member = guild.get_member(int(m.group(1))) if guild else None
        return f"@{html.escape(member.display_name)}" if member else f"@{m.group(1)}"

    def stamp(m):
        return datetime.fromtimestamp(int(m.group(1)), timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    text = re.sub(r"&lt;@!?(\d+)&gt;", mention, text)
    text = re.sub(r"&lt;t:(\d+)(?::[a-zA-Z])?&gt;", stamp, text)
    text = re.sub(r"^#{1,3} ?(.+)$", r"<b>\1</b>", text, flags=re.M)
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text)
    text = re.sub(r"`([^`\n]+)`", r"<code>\1</code>", text)
    text = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", r'<a href="\2" rel="noopener noreferrer">\1</a>', text)
    return text.replace("\n", "<br>")


def _render(message: discord.Message, guild) -> str:
    author = message.author
    parts = []
    if message.content:
        parts.append(f"<div>{_fmt(message.content, guild)}</div>")
    for component in message.components:
        text = "\n".join(_flatten(component))
        if text:
            parts.append(f'<div class="card">{_fmt(text, guild)}</div>')
    for embed in message.embeds:
        text = "\n".join(x for x in (embed.title, embed.description) if x)
        if text:
            parts.append(f'<div class="card">{_fmt(text, guild)}</div>')
    for att in message.attachments:
        name = html.escape(att.filename)
        url = html.escape(att.url)
        img = f'<img src="{url}" alt="{name}">' if (att.content_type or "").startswith("image/") else ""
        parts.append(f'<div class="att">📎 <a href="{url}" rel="noopener noreferrer">{name}</a>{img}</div>')
    if not parts:
        return ""
    when = message.created_at.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    tag = '<span class="bot">BOT</span>' if author.bot else ""
    avatar = html.escape(author.display_avatar.url)
    return (
        f'<div class="msg"><img class="av" src="{avatar}" alt="">'
        f'<div><span class="who">{html.escape(author.display_name)}</span>{tag}'
        f'<span class="time">{when}</span><div class="body">{"".join(parts)}</div></div></div>'
    )


async def build_transcript(channel: discord.abc.Messageable):
    """Returns (html_bytes, rendered_message_count) for everything said in the channel."""
    guild = getattr(channel, "guild", None)
    rows = []
    async for message in channel.history(limit=MAX_MESSAGES, oldest_first=True):
        row = _render(message, guild)
        if row:
            rows.append(row)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    name = html.escape(getattr(channel, "name", "ticket"))
    page = (
        f'<!doctype html><html><head><meta charset="utf-8">'
        f'<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; img-src https:; style-src \'unsafe-inline\'">'
        f'<title>Transcript #{name}</title>'
        f"<style>{CSS}</style></head><body>"
        f'<div class="head"><h1>#{name}</h1><p>{len(rows)} messages • saved {now}</p></div>'
        f'{"".join(rows)}</body></html>'
    )
    return page.encode("utf-8"), len(rows)
