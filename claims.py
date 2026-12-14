"""The claim system.

    DMED       A claim marks the game as DMed (game link, scout id and time are saved). It locks the game for
               72 hours, then anyone can claim it again. A game marked GC stays locked.
    CLAIM      A scout posts a Roblox game link in CLAIM_INPUT_CHANNEL_ID. The bot posts the normal game card in
               CLAIMS_CHANNEL_ID, opens a thread on it, @mentions the scout there and asks for the owner's Discord ID
               and a screenshot of the DM (proof). Thread link, scout id and game link are saved in the database.
               While a game is locked, a scout posting it is told who DMed it and when it opens again.
    /stats     shows "Status: DMed / Unclaimed" (see feeds.py, it reads the claim from the database).
    /mark      Executives only. Marks a claimed game as GC with a studio name. One game can have many GCs.
    CLAIM LOGS Every day at 00:00 UTC the previous day's GCs are posted in GC_LOG_CHANNEL_ID as links only
               (one claim-thread link per GC). A missed day (bot offline at midnight) is posted on the next start.
"""

import asyncio
import re
import traceback
from datetime import datetime, timedelta, timezone
from typing import Optional

import discord
from discord import app_commands

import database as db
import feeds
from feeds import PLACE_RE, THUMBNAILS, GameStatsError, GameView, fetch_game_data
from tickets import is_image, parse_discord_id

CLAIM_INPUT_CHANNEL_ID = 1579065780434116628  # scouts send game links here
CLAIMS_CHANNEL_ID = 1579056094343331890  # the bot posts the game card + thread here
GC_LOG_CHANNEL_ID = 1579067690289733632  # daily claim logs (links only)
EXECUTIVE_ROLE_ID = 1573289357123784835  # who may use /mark

MAX_LINKS_PER_MESSAGE = 5  # games claimed from one message
THREAD_ARCHIVE_MINUTES = 10080  # 7 days
KNOWN_STUDIOS = ("Ape Studios", "Increates", "Indigo VC", "Creator Exchange", "Misfits", "Mockybird Studios")  # /mark suggestions
LOG_LOOP_RETRY = 300  # seconds before a failed daily log is tried again
LOG_DAY_KEY = "gc_log_day"  # meta: the last UTC day whose GCs were logged

_OWNER_ID_RE = re.compile(r"<@!?\d{17,20}>|discord(?:app)?\.com/users/\d{17,20}|(?<!\d)\d{17,20}(?!\d)", re.I)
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
    where = f" · {rec['thread_url']}" if rec.get("thread_url") else " (still being set up)"
    if await db.gcs_for(rec["uid"]):
        opens = "It is marked GC, so it stays locked."
    else:
        opens = f"It can be claimed again <t:{rec['claimed_at'] + db.CLAIM_LOCK}:R>."
    return f"⚠️ **{_esc(rec['name'])}** was already DMed by <@{rec['scout_id']}> <t:{rec['claimed_at']}:R>{where}\n{opens}"


def _thread_name(rec: dict) -> str:
    return re.sub(r"\s+", " ", rec["name"]).strip()[:100] or f"Game {rec['uid']}"


def _thread_prompt(rec: dict) -> str:
    return (
        f"<@{rec['scout_id']}> you marked **{_esc(rec['name'])}** as **DMed** <t:{rec['claimed_at']}:f>.\n"
        f"<{rec['game_url']}>\n"
        "Please send here:\n"
        "1. The game owner's **Discord User ID**\n"
        "2. A **screenshot of your DM** with the owner (proof)\n\n"
        "You can send both in one message or separately."
    )


async def _claim_game(bot, message: discord.Message, place_id: str):
    author = message.author

    async def reply(text: str):
        try:
            await message.reply(text, mention_author=False, allowed_mentions=NO_MENTIONS)
        except discord.HTTPException:
            pass  # the message was deleted meanwhile

    # instant check, no Roblox request needed
    existing = await db.claim_by_place(int(place_id))
    if existing and existing["thread_id"] and await db.claim_locked(existing):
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

    card = thread = None
    try:  # if anything fails the claim is undone, so the game never stays blocked for nothing
        channel = await _get_channel(bot, CLAIMS_CHANNEL_ID)
        if not isinstance(channel, discord.TextChannel):
            raise RuntimeError(f"claims channel {CLAIMS_CHANNEL_ID} not found or not a text channel")
        card = await channel.send(view=GameView(data), allowed_mentions=NO_MENTIONS)
        thread = await card.create_thread(name=_thread_name(rec), auto_archive_duration=THREAD_ARCHIVE_MINUTES)
        await thread.send(_thread_prompt(rec), allowed_mentions=discord.AllowedMentions(users=[author]))
        await db.attach_claim_thread(uid, channel.id, card.id, thread.id, thread.jump_url)
    except Exception as e:
        print(f"[claims] claiming {uid} failed: {e!r}")
        await db.abort_claim(uid)
        for obj in (thread, card):
            if obj is not None:
                try:
                    await obj.delete()
                except discord.HTTPException:
                    pass
        return await reply("Couldn't set up the claim, so the game was NOT claimed. Check my permissions in the claims channel (send messages, create threads) and try again.")

    await reply(
        f"✅ Marked **{_esc(rec['name'])}** as **DMed**: {thread.jump_url}\n"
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


# ============================================================ THREAD: owner id + proof from the claiming scout


def _find_owner_id(text: str) -> Optional[int]:
    for token in _OWNER_ID_RE.findall(text or ""):
        if (value := parse_discord_id(token)) is not None:
            return value
    return None


async def _handle_thread_message(message: discord.Message):
    rec = await db.claim_by_thread(message.channel.id)
    if rec is None or message.author.id != rec["scout_id"]:
        return
    owner = _find_owner_id(message.content)
    proof = any(is_image(a) for a in message.attachments)
    if owner is None and not proof:
        return
    had_both = bool(rec["owner_discord_id"] and rec["proof_message_id"])
    if owner is not None:
        await db.set_claim_owner(rec["thread_id"], owner)
    if proof:
        await db.set_claim_proof(rec["thread_id"], message.id)
    try:
        await message.add_reaction("✅")
    except discord.HTTPException:
        pass
    now = await db.claim_by_thread(rec["thread_id"])
    if now and now["owner_discord_id"] and now["proof_message_id"] and not had_both:
        await message.channel.send("✅ Owner ID and proof received, thanks!", allowed_mentions=NO_MENTIONS)


# ============================================================ /mark (Executives): GC + studio


def _clean_studio(text: str) -> str:
    text = " ".join((text or "").split())[:60]
    return next((s for s in KNOWN_STUDIOS if s.casefold() == text.casefold()), text)


async def _find_claim(text: str) -> Optional[dict]:
    """A finished claim from what /mark was given: an id from the list, a Roblox link or a name."""
    text = text.strip()
    rec = None
    if text.isdigit() and len(text) <= 18:
        rec = await db.claim(int(text))
    elif m := PLACE_RE.search(text):
        rec = await db.claim_by_place(int(m.group(1)))
    elif rows := await db.find_claims(text, limit=2):
        exact = [r for r in rows if r["name"].lower() == text.lower()]
        if len(rows) == 1 or exact:
            rec = await db.claim((exact or rows)[0]["uid"])
    return rec if rec and rec["thread_id"] else None


@app_commands.command(name="mark", description="Mark a claimed game as GC with a studio (Executives only)")
@app_commands.describe(game="Pick a claimed game, or paste its Roblox link", studio="The studio the GC is with")
@app_commands.guild_only()
@app_commands.checks.cooldown(1, 3.0)
@executives_only()
async def mark_command(interaction: discord.Interaction, game: str, studio: str):
    await interaction.response.defer(ephemeral=True)

    async def reply(text: str):
        await interaction.followup.send(text, ephemeral=True, allowed_mentions=NO_MENTIONS)

    rec = await _find_claim(game)
    if rec is None:
        return await reply("I couldn't find that claimed game. Pick it from the list, or paste its Roblox link (only claimed games can be marked).")
    studio = _clean_studio(studio)
    if not studio:
        return await reply("Type the studio name.")
    if not await db.add_gc(rec["uid"], studio, interaction.user.id):
        return await reply(f"**{_esc(rec['name'])}** is already marked as GC with **{_esc(studio)}**.")

    total = len(await db.gcs_for(rec["uid"]))
    try:  # note in the claim thread (a failure here must not undo the GC)
        thread = await _get_channel(interaction.client, rec["thread_id"])
        if thread is not None:
            await thread.send(f"🤝 Marked as **GC** with **{_esc(studio)}** by {interaction.user.mention}.", allowed_mentions=NO_MENTIONS)
    except discord.HTTPException as e:
        print(f"[claims] couldn't note the GC in thread {rec['thread_id']}: {e!r}")
    await reply(
        f"✅ **{_esc(rec['name'])}** marked as **GC** with **{_esc(studio)}** "
        f"({total} GC{'s' if total != 1 else ''} on this game). It goes into the next 12 AM UTC claim log."
    )


@mark_command.autocomplete("game")
async def _mark_games(interaction: discord.Interaction, current: str):
    if not is_executive(interaction.user):
        return []
    rows = await db.find_claims(current)
    return [
        app_commands.Choice(name=(f"{r['name']} · {r['gcs']} GC" if r["gcs"] else r["name"])[:100], value=str(r["uid"]))
        for r in rows
    ]


@mark_command.autocomplete("studio")
async def _mark_studios(interaction: discord.Interaction, current: str):
    if not is_executive(interaction.user):
        return []
    cur = current.strip().casefold()
    return [app_commands.Choice(name=s, value=s) for s in KNOWN_STUDIOS if cur in s.casefold()]


# ============================================================ daily claim logs (00:00 UTC, links only)


async def _post_log(bot, rows: list):
    channel = await _get_channel(bot, GC_LOG_CHANNEL_ID)
    if channel is None or not hasattr(channel, "send"):
        raise RuntimeError(f"claim log channel {GC_LOG_CHANNEL_ID} not found")
    chunk = ""
    for url in (r["thread_url"] for r in rows):  # one link per GC, in the order they were made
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
            elif isinstance(channel, discord.Thread) and channel.parent_id == CLAIMS_CHANNEL_ID:
                await _handle_thread_message(message)
        except Exception:
            traceback.print_exc()

    bot.add_listener(on_message, "on_message")


def start(bot) -> list:
    """Starts the daily claim-log task. Keep the task (main.py cancels it on shutdown)."""
    return [asyncio.get_running_loop().create_task(_log_loop(bot), name="gc-log")]
