"""The claim system.

    DMED       A claim marks the game as DMed (game link, scout id and time are saved). It locks the game for
               72 hours, then anyone can claim it again. A game marked GC stays locked.
    CLAIM      A scout posts a Roblox game link in CLAIM_INPUT_CHANNEL_ID. The bot posts the game card (with the
               outreach prompt and game link) in CLAIMS_CHANNEL_ID and saves the game link, scout id and time. No thread, owner ID or screenshot.
               While a game is locked, a scout posting it is told who DMed it and when it opens again.
    /stats     shows "Status: DMed / Unclaimed" (see feeds.py, it reads the claim from the database).
    /mark      Executives only. Marks a claimed game as GC / Denied / Deal done, with an optional typed studio name.
               One game can have many marks. Only GC keeps a game locked and goes into the daily log.
    CLAIM LOGS Every day at 00:00 UTC the previous day's GCs are posted in GC_LOG_CHANNEL_ID as links only
               (one game-card link per GC). A missed day (bot offline at midnight) is posted on the next start.
"""

import asyncio
import traceback
from datetime import datetime, timedelta, timezone
from typing import Optional

import discord
from discord import app_commands

import database as db
import feeds
from feeds import PLACE_RE, THUMBNAILS, GameStatsError, GameView, fetch_game_data

CLAIM_INPUT_CHANNEL_ID = 1579065780434116628  # scouts send game links here
CLAIMS_CHANNEL_ID = 1579056094343331890  # the bot posts the game card here
GC_LOG_CHANNEL_ID = 1579067690289733632  # daily claim logs (links only)
EXECUTIVE_ROLE_ID = 1573289357123784835  # who may use /mark

MAX_LINKS_PER_MESSAGE = 5  # games claimed from one message
KNOWN_STUDIOS = ("Ape Studios", "Increates", "Indigo VC", "Creator Exchange", "Misfits", "Mockybird Studios")  # typed studio names that match one get its exact spelling
STATUSES = ("GC", "Denied", "Deal done")  # /mark: what a game is marked as
STATUS_CHOICES = [app_commands.Choice(name=s, value=s) for s in STATUSES]
LOG_LOOP_RETRY = 300  # seconds before a failed daily log is tried again
LOG_DAY_KEY = "gc_log_day"  # meta: the last UTC day whose GCs were logged

NO_MENTIONS = discord.AllowedMentions.none()


def _esc(text) -> str:
    return discord.utils.escape_markdown(str(text or ""))


def is_executive(user) -> bool:
    """Admin, or a member with the Executive role."""
    if feeds.is_admin(user.id):
        return True
    return isinstance(user, discord.Member) and user.get_role(EXECUTIVE_ROLE_ID) is not None


def executives_only():
    async def check(interaction: discord.Interaction) -> bool:
        if is_executive(interaction.user):
            return True
        raise app_commands.CheckFailure("Only Executives can use this command.")

    return app_commands.check(check)


async def _get_channel(client, channel_id: int):
    channel = client.get_channel(channel_id)
    if channel is None:
        try:
            channel = await client.fetch_channel(channel_id)
        except discord.HTTPException:
            return None
    return channel


# ============================================================ CLAIMING (game link in the input channel)


async def _already_claimed_text(rec: dict) -> str:
    where = f" · {rec['card_url']}" if rec.get("card_url") else " (still being set up)"
    if await db.gcs_for(rec["uid"], "GC"):
        opens = "It is marked GC, so it stays locked."
    else:
        opens = f"It can be claimed again <t:{rec['claimed_at'] + db.CLAIM_LOCK}:R>."
    return f"⚠️ **{_esc(rec['name'])}** was already DMed by <@{rec['scout_id']}> <t:{rec['claimed_at']}:R>{where}\n{opens}"


_place_locks: dict = {}  # place id -> [lock, users]: whoever posted first is served first, even while waiting on Roblox


async def _claim_game(bot, message: discord.Message, place_id: str):
    async def notify(seconds: float):
        await message.reply(
            "⏳ Roblox is rate limiting me. I'll keep retrying, no need to send the link again.",
            mention_author=False, allowed_mentions=NO_MENTIONS,
        )

    entry = _place_locks.setdefault(place_id, [asyncio.Lock(), 0])
    entry[1] += 1
    try:
        async with entry[0]:
            with feeds.patient(feeds.CLAIM_PATIENCE, notify):
                await _do_claim(bot, message, place_id)
    finally:
        entry[1] -= 1
        if not entry[1]:  # nobody else is waiting: don't keep a lock for every link ever posted
            _place_locks.pop(place_id, None)


async def _do_claim(bot, message: discord.Message, place_id: str):
    author = message.author

    async def reply(text: str):
        try:
            await message.reply(text, mention_author=False, allowed_mentions=NO_MENTIONS)
        except discord.HTTPException:
            pass  # the message was deleted meanwhile

    # instant check, no Roblox request needed
    existing = await db.claim_by_place(int(place_id))
    if existing and existing["message_id"] and await db.claim_locked(existing):
        return await reply(await _already_claimed_text(existing))
    try:
        data = await fetch_game_data(f"https://www.roblox.com/games/{place_id}", with_links=True, thumbs=THUMBNAILS)
    except GameStatsError as e:
        return await reply(str(e))

    game = data["game"]
    uid, root = int(data["universe_id"]), int(game.get("rootPlaceId") or place_id)
    rec = {
        "uid": uid, "name": str(game.get("name") or f"Game {uid}"), "place_id": root,
        "game_url": f"https://www.roblox.com/games/{root}", "scout_id": author.id,
        "claimed_at": int(datetime.now(timezone.utc).timestamp()),
    }
    if existing := await db.begin_claim(rec):  # one atomic write: two scouts at once can't both get through
        return await reply(await _already_claimed_text(existing))

    try:  # if anything fails the claim is undone, so the game never stays blocked for nothing
        channel = await _get_channel(bot, CLAIMS_CHANNEL_ID)
        if channel is None or not hasattr(channel, "send"):
            raise RuntimeError(f"claims channel {CLAIMS_CHANNEL_ID} not found")
        status = f"DMed by <@{author.id}> <t:{rec['claimed_at']}:f>"
        view = GameView(data, status=status, prompt=feeds.PROMPT)  # the card ends with the outreach message and game link
        card = await channel.send(view=view, allowed_mentions=NO_MENTIONS)
        await db.attach_claim_card(uid, channel.id, card.id, card.jump_url)
    except Exception as e:
        print(f"[claims] claiming {uid} failed: {e!r}")
        await db.abort_claim(uid)
        return await reply("Couldn't post the game card, so the game was NOT marked as DMed. Check my permissions in the claims channel and try again.")

    await reply(
        f"✅ Marked **{_esc(rec['name'])}** as **DMed**: {card.jump_url}\n"
        f"It can be claimed again <t:{rec['claimed_at'] + db.CLAIM_LOCK}:R>."
    )


async def _handle_claim_message(bot, message: discord.Message):
    if not feeds.is_scout(message.author):
        return
    seen = []
    for place_id in PLACE_RE.findall(message.content or ""):
        if place_id not in seen:
            seen.append(place_id)
    for place_id in seen[:MAX_LINKS_PER_MESSAGE]:
        await _claim_game(bot, message, place_id)


# ============================================================ /mark (Executives): GC + studio


def clean_studio(text: str) -> str:
    text = " ".join((text or "").split())[:60]
    return next((s for s in KNOWN_STUDIOS if s.casefold() == text.casefold()), text)


async def _find_claim(text: str) -> Optional[dict]:
    """A finished claim from what /mark was given: an id from the list, a Roblox link or a name."""
    text = text.strip()
    rec = None
    if text.isdecimal() and len(text) <= 18:
        rec = await db.claim(int(text))
    elif m := PLACE_RE.search(text):
        rec = await db.claim_by_place(int(m.group(1)))
    elif rows := await db.find_claims(text, limit=2):
        exact = [r for r in rows if r["name"].lower() == text.lower()]
        if len(rows) == 1 or exact:
            rec = await db.claim((exact or rows)[0]["uid"])
    return rec if rec and rec["message_id"] else None


@app_commands.command(name="mark", description="Mark a claimed game as GC, Denied or Deal done, optionally with a studio (Executives only)")
@app_commands.describe(
    game="Pick a claimed game, or paste its Roblox link",
    status="GC, Denied or Deal done",
    studio="(Optional) The studio name: just type it",
)
@app_commands.choices(status=STATUS_CHOICES)
@app_commands.guild_only()
@app_commands.checks.cooldown(1, 3.0)
@executives_only()
async def mark_command(interaction: discord.Interaction, game: str, status: app_commands.Choice[str], studio: Optional[str] = None):
    await interaction.response.defer(ephemeral=True)

    async def reply(text: str):
        await interaction.followup.send(text, ephemeral=True, allowed_mentions=NO_MENTIONS)

    rec = await _find_claim(game)
    if rec is None:
        return await reply("I couldn't find that claimed game. Pick it from the list, or paste its Roblox link (only claimed games can be marked).")
    label = status.value if status.value in STATUSES else "GC"
    studio = clean_studio(studio)  # "" when left empty
    with_studio = f" with **{_esc(studio)}**" if studio else ""
    if not await db.add_gc(rec["uid"], studio, interaction.user.id, label):
        return await reply(f"**{_esc(rec['name'])}** is already marked as **{label}**{with_studio}.")

    total = len(await db.gcs_for(rec["uid"], label))
    if label == "GC":
        tail = f"({total} GC{'s' if total != 1 else ''} on this game). It goes into the next 12 AM UTC claim log."
    else:
        tail = f"({total} {label} mark{'s' if total != 1 else ''} on this game). It is not part of the GC claim log."
    await reply(f"✅ **{_esc(rec['name'])}** marked as **{label}**{with_studio} {tail}")


@mark_command.autocomplete("game")
async def _mark_games(interaction: discord.Interaction, current: str):
    if not is_executive(interaction.user):
        return []
    rows = await db.find_claims(current)
    return [
        app_commands.Choice(name=(f"{r['name']} · {r['statuses'].replace(',', ', ')}" if r["statuses"] else r["name"])[:100], value=str(r["uid"]))
        for r in rows
    ]


# ============================================================ daily claim logs (00:00 UTC, links only)


async def _post_log(bot, rows: list):
    channel = await _get_channel(bot, GC_LOG_CHANNEL_ID)
    if channel is None or not hasattr(channel, "send"):
        raise RuntimeError(f"claim log channel {GC_LOG_CHANNEL_ID} not found")
    chunk = ""
    for url in (r["card_url"] for r in rows):  # one link per GC, in the order they were made
        if chunk and len(chunk) + len(url) + 1 > 1900:
            await channel.send(chunk, allowed_mentions=NO_MENTIONS, suppress_embeds=True)
            chunk = ""
        chunk += url if not chunk else "\n" + url
    if chunk:
        await channel.send(chunk, allowed_mentions=NO_MENTIONS, suppress_embeds=True)


async def send_pending_logs(bot):
    """Posts the GCs of every finished UTC day that was not logged yet (normally just yesterday)."""
    today = datetime.now(timezone.utc).date()
    raw = await db.meta_get(LOG_DAY_KEY)
    try:
        last = datetime.strptime(raw, "%Y-%m-%d").date()
    except (TypeError, ValueError):  # first run: nothing older than today is ever back-posted
        last = today - timedelta(days=1)
        await db.meta_set(LOG_DAY_KEY, last.isoformat())
    day = last + timedelta(days=1)
    while day < today:
        start = int(datetime(day.year, day.month, day.day, tzinfo=timezone.utc).timestamp())
        if rows := await db.gcs_between(start, start + 86400):
            await _post_log(bot, rows)
        await db.meta_set(LOG_DAY_KEY, day.isoformat())  # only after it was sent: a failure retries the same day
        day += timedelta(days=1)


async def _log_loop(bot):
    await bot.wait_until_ready()
    while True:
        try:
            await send_pending_logs(bot)
        except asyncio.CancelledError:
            raise
        except Exception:
            traceback.print_exc()
            await asyncio.sleep(LOG_LOOP_RETRY)
            continue
        now = datetime.now(timezone.utc)
        midnight = datetime(now.year, now.month, now.day, tzinfo=timezone.utc) + timedelta(days=1)
        await asyncio.sleep(max(1.0, (midnight - now).total_seconds() + 1))


# ============================================================ wiring


def register(bot):
    bot.tree.add_command(mark_command)

    async def on_message(message: discord.Message):
        if message.author.bot or message.guild is None or message.guild.id != feeds.GUILD_ID:
            return
        channel = message.channel
        try:
            if channel.id == CLAIM_INPUT_CHANNEL_ID:
                await _handle_claim_message(bot, message)
        except Exception:
            traceback.print_exc()

    bot.add_listener(on_message, "on_message")


def start(bot) -> list:
    """Starts the daily claim-log task. Keep the task (main.py cancels it on shutdown)."""
    return [asyncio.get_running_loop().create_task(_log_loop(bot), name="gc-log")]
