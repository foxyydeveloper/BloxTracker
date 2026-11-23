"""Scout game submissions: /submit-game for scouts, /remove-game for the bot admin only.

Every submission opens a private ticket channel named after the game. The card at the top has
Game link / Owner Discord / Close Submission buttons. Closing (or /remove-game) saves an HTML
transcript to TRANSCRIPT_CHANNEL_ID and DMs it to the scout before the channel is deleted.

Submitted games are stored permanently in submitted_games.json (keyed by Roblox universe ID, so
two different place links of the same game count as the same game).
"""

import asyncio
import json
import os
import re
import time
from io import BytesIO
from typing import Optional

import discord
from discord import app_commands

import utils
from transcripts import build_transcript
from utils import PLACE_RE, THUMBNAILS, GameStatsError, GameView, fetch_game_data, get_emoji, is_image

# ------------------------------------------------------------------ config

ADMIN_ID = 1546479900377223240  # <- YOUR Discord user ID (the only person who can use admin commands)
SCOUT_ROLE_ID = 1574388698403835986  # role allowed to use /submit-game (0 = everyone; the admin can always use it)
STAFF_ROLE_ID = 1573289357123784835  # role that can see every ticket and close them (0 = only the admin / Manage Channels)
TICKET_CATEGORY_ID = 0  # category the ticket channels are created in (0 = no category)
TRANSCRIPT_CHANNEL_ID = 0  # channel that receives the transcripts (0 = DM to the scout only)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SUBMISSIONS_FILE = os.path.join(BASE_DIR, "submitted_games.json")

DEAL_LABELS = {
    "full_sale": "Selling full game",
    "revenue_share": "$[Y] for X%",
    "liveops": "LiveOPS Partnership",
    "open": "Open to all offers",
}

# ----------------------------------------------------------------- storage


def _load() -> dict:
    try:
        with open(SUBMISSIONS_FILE) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        # Never overwrite a damaged file (that would wipe the permanent list): keep it aside.
        backup = f"{SUBMISSIONS_FILE}.corrupt-{int(time.time())}"
        try:
            os.replace(SUBMISSIONS_FILE, backup)
        except OSError:
            pass
        print(f"[submit] {SUBMISSIONS_FILE} was unreadable ({e}); moved to {backup}")
        return {}


_games = _load()  # universe id (str) -> submission record
_lock = None  # created lazily so it belongs to the bot's event loop
_closing = set()  # channel ids being closed right now (stops double-clicks / two staff at once)


def _get_lock() -> asyncio.Lock:
    global _lock
    if _lock is None:
        _lock = asyncio.Lock()
    return _lock


def _save() -> bool:
    """Atomic write (temp file, then replace) so a crash can't leave a half-written file."""
    tmp = f"{SUBMISSIONS_FILE}.tmp"
    try:
        with open(tmp, "w") as f:
            json.dump(_games, f, indent=2)
        os.replace(tmp, SUBMISSIONS_FILE)
        return True
    except OSError as e:
        print(f"[submit] couldn't save {SUBMISSIONS_FILE}: {e}")
        return False


print(f"[submit] loaded {len(_games)} submitted games")
if not ADMIN_ID:
    print("[submit] ADMIN_ID is not set in submissions.py: admin commands are locked for everyone")

# ------------------------------------------------------------------ checks


def is_admin(user_id: int) -> bool:
    return bool(ADMIN_ID) and user_id == ADMIN_ID


def admin_only():
    """Only ADMIN_ID may use the command (server admins and owners included: they are NOT enough)."""

    async def predicate(interaction: discord.Interaction) -> bool:
        if is_admin(interaction.user.id):
            return True
        raise app_commands.CheckFailure("This command is admin-only.")

    return app_commands.check(predicate)


def scouts_only():
    async def predicate(interaction: discord.Interaction) -> bool:
        if not SCOUT_ROLE_ID or is_admin(interaction.user.id):
            return True
        if isinstance(interaction.user, discord.Member) and interaction.user.get_role(SCOUT_ROLE_ID):
            return True
        raise app_commands.CheckFailure("Only scouts can use this command.")

    return app_commands.check(predicate)


# ----------------------------------------------------------------- helpers


def deal_text(key: str, price: Optional[int], percent: Optional[int]) -> str:
    if key == "revenue_share":
        return f"${price:,} for {percent}%"
    return DEAL_LABELS[key]


def parse_owner_id(text: str) -> Optional[int]:
    text = (text or "").strip()
    m = re.fullmatch(r"\d{1,20}", text) or re.search(r"/users/(\d+)", text)
    return int(m.group(1) if m.lastindex else m.group(0)) if m else None


async def verify_owner(game: dict, owner_id: int) -> str:
    """Checks that owner_id really owns the game (the creator, or the group's owner for group games).
    Returns the owner's Roblox name; raises GameStatsError if it doesn't match or can't be checked."""
    creator = game.get("creator") or {}
    if creator.get("type") == "Group":
        owner = (await utils._group_info(creator.get("id"))).get("owner") or {}
        real_id, name = owner.get("userId"), owner.get("username") or owner.get("displayName")
    else:
        real_id, name = creator.get("id"), creator.get("name")
    if real_id is None:
        raise GameStatsError("I couldn't confirm who owns that game right now (Roblox didn't tell me). Try again soon.")
    if int(real_id) != owner_id:
        raise GameStatsError(f"❌ `{owner_id}` is not the owner of **{game['name']}**. Double-check the Owner ID.")
    return name or str(owner_id)


def parse_discord_id(text: str) -> Optional[int]:
    """Accepts a Discord user ID, a <@mention> or a discord.com/users/ID link."""
    text = (text or "").strip()
    m = re.fullmatch(r"<@!?(\d{15,21})>|(\d{15,21})", text) or re.search(r"discord(?:app)?\.com/users/(\d{15,21})", text)
    if not m:
        return None
    return int(next(g for g in m.groups() if g))


def ticket_name(game_name: str, uid: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", game_name.lower()).strip("-")[:90]
    return slug or f"submission-{uid}"


def can_manage(member, rec: Optional[dict]) -> bool:
    """Admin, the scout who submitted, the staff role, or anyone with Manage Channels."""
    if is_admin(member.id) or (rec and rec.get("scout_id") == member.id):
        return True
    if isinstance(member, discord.Member):
        if STAFF_ROLE_ID and member.get_role(STAFF_ROLE_ID):
            return True
        return member.guild_permissions.manage_channels
    return False


def rec_for_channel(channel_id: int):
    for uid, rec in _games.items():
        if rec.get("channel_id") == channel_id:
            return uid, rec
    return None, None


async def _get_channel(client, channel_id: int):
    return client.get_channel(channel_id) or await client.fetch_channel(channel_id)


# ------------------------------------------------------------ the ticket card


class CloseSubmissionButton(discord.ui.DynamicItem[discord.ui.Button], template=r"submission:close:(?P<uid>\d+)"):
    """Survives bot restarts: Discord only sends us the custom_id, which carries the universe ID."""

    def __init__(self, uid: str):
        super().__init__(
            discord.ui.Button(
                style=discord.ButtonStyle.danger,
                label="Close Submission",
                emoji="🔒",
                custom_id=f"submission:close:{uid}",
            )
        )
        self.uid = uid

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match):
        return cls(match["uid"])

    async def callback(self, interaction: discord.Interaction):
        rec = _games.get(self.uid)
        if rec is None or rec.get("channel_id") != interaction.channel_id:
            return await interaction.response.send_message("This submission is no longer open.", ephemeral=True)
        if not can_manage(interaction.user, rec):
            return await interaction.response.send_message(
                "Only the scout who submitted this, or staff, can close it.", ephemeral=True
            )
        await interaction.response.send_message(
            "Close this submission? A transcript is saved first, then the channel is deleted.",
            view=ConfirmClose(self.uid),
            ephemeral=True,
        )


class ConfirmClose(discord.ui.View):
    def __init__(self, uid: str):
        super().__init__(timeout=60)
        self.uid = uid

    @discord.ui.button(label="Yes, close it", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stop()
        rec = _games.get(self.uid)
        if rec is None or rec.get("channel_id") != interaction.channel_id or not can_manage(interaction.user, rec):
            return await interaction.response.edit_message(content="This submission can't be closed from here.", view=None)
        await interaction.response.edit_message(content="🔒 Saving the transcript and closing...", view=None)
        channel = interaction.channel
        try:
            await channel.send(f"🔒 Submission closed by {interaction.user.mention}. Saving the transcript...",
                               allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            pass
        ok, note = await close_ticket(interaction.client, channel, interaction.user, self.uid)
        if not ok:  # the channel still exists, so tell them there
            try:
                await interaction.edit_original_response(content=f"⚠️ {note}")
            except discord.HTTPException:
                pass

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stop()
        await interaction.response.edit_message(content="Cancelled, the submission stays open.", view=None)


class SubmissionView(GameView):
    """The normal game card with a submission header on top.
    Top row: Game link | Owner Discord | Close Submission."""

    def __init__(self, data: dict, proof_name: str, rec: dict, uid: str):
        super().__init__(data, [proof_name], detailed=True)

        row = [
            discord.ui.Button(
                style=discord.ButtonStyle.link, label="Game Link", url=rec["link"], emoji=get_emoji("roblox")
            )
        ]
        if rec.get("owner_discord_id"):
            row.append(
                discord.ui.Button(
                    style=discord.ButtonStyle.link,
                    label="Owner Discord",
                    url=f"https://discord.com/users/{rec['owner_discord_id']}",
                    emoji=get_emoji("discord"),
                )
            )
        row.append(CloseSubmissionButton(uid))

        owner = (
            f"**Owner:** [{discord.utils.escape_markdown(rec['owner_name'])}](https://www.roblox.com/users/{rec['owner_id']}/profile)"
            f" (`{rec['owner_id']}`)"
        )
        if rec.get("owner_discord_id"):
            owner += f" • <@{rec['owner_discord_id']}> *(Discord: scout-provided)*"
        top = discord.ui.Container(
            discord.ui.TextDisplay(f"## 📥 {discord.utils.escape_markdown(rec['name'])}\n-# New game submission"),
            discord.ui.TextDisplay(
                "\n".join(
                    [
                        f"**Scout:** <@{rec['scout_id']}>",
                        owner,
                        f"**Deal:** {rec['deal']}",
                        f"**Submitted:** <t:{rec['submitted_at']}:R>",
                    ]
                )
            ),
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
    def __init__(self, rec: Optional[dict], channel_name: str, closed_by, count: int, filename: str):
        super().__init__()
        lines = [f"## 🧾 Transcript: {discord.utils.escape_markdown(rec['name']) if rec else channel_name}"]
        if rec:
            lines.append(f"**Scout:** <@{rec['scout_id']}>  •  **Deal:** {rec['deal']}")
            lines.append(f"**Game:** {rec['link']}")
        lines.append(f"**Closed by:** {closed_by.mention}  •  **Messages:** {count}  •  <t:{int(time.time())}:f>")
        self.add_item(
            discord.ui.Container(
                discord.ui.TextDisplay("\n".join(lines)),
                discord.ui.File(f"attachment://{filename}"),
                accent_colour=discord.Colour(0x57F287),
            )
        )


# --------------------------------------------------------- ticket lifecycle


async def create_ticket(interaction: discord.Interaction, uid: str, game_name: str) -> discord.TextChannel:
    guild = interaction.guild
    can_talk = discord.PermissionOverwrite(
        view_channel=True, send_messages=True, read_message_history=True, attach_files=True
    )
    overwrites = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        guild.me: discord.PermissionOverwrite(
            view_channel=True,
            send_messages=True,
            read_message_history=True,
            attach_files=True,
            embed_links=True,
            manage_channels=True,
            manage_messages=True,
        ),
        interaction.user: can_talk,
    }
    staff = guild.get_role(STAFF_ROLE_ID) if STAFF_ROLE_ID else None
    if staff:
        overwrites[staff] = can_talk
    admin = guild.get_member(ADMIN_ID) if ADMIN_ID else None
    if admin:
        overwrites[admin] = can_talk
    category = guild.get_channel(TICKET_CATEGORY_ID) if TICKET_CATEGORY_ID else None
    if not isinstance(category, discord.CategoryChannel):
        category = None
    return await guild.create_text_channel(
        name=ticket_name(game_name, uid),
        category=category,
        overwrites=overwrites,
        topic=f"Game submission • universe {uid} • scout {interaction.user.id}",
        reason=f"Game submission by {interaction.user}",
    )


async def close_ticket(client, channel, closed_by, uid: Optional[str]):
    """Saves the transcript, then deletes the channel. The channel is only deleted once the
    transcript reached the log channel or the scout's DMs. Returns (ok, message)."""
    if channel.id in _closing:
        return False, "This ticket is already being closed."
    _closing.add(channel.id)
    try:
        return await _close_ticket(client, channel, closed_by, uid)
    finally:
        _closing.discard(channel.id)


async def _close_ticket(client, channel, closed_by, uid: Optional[str]):
    rec = _games.get(uid) if uid else None
    try:
        data, count = await build_transcript(channel)
    except Exception as e:
        print(f"[submit] transcript for #{channel.name} failed: {e!r}")
        return False, "Couldn't build the transcript, so the channel was left open."

    if len(data) > channel.guild.filesize_limit:
        return False, "The transcript is too big to upload to Discord, so the channel was left open."
    filename = f"transcript-{channel.name}.html"[:80]
    delivered = False
    if TRANSCRIPT_CHANNEL_ID:
        try:
            log = await _get_channel(client, TRANSCRIPT_CHANNEL_ID)
            await log.send(
                view=TranscriptView(rec, channel.name, closed_by, count, filename),
                files=[discord.File(BytesIO(data), filename=filename)],
                allowed_mentions=discord.AllowedMentions.none(),
            )
            delivered = True
        except Exception as e:
            print(f"[submit] couldn't post transcript to {TRANSCRIPT_CHANNEL_ID}: {e!r}")
    if rec:
        try:
            scout = await client.fetch_user(rec["scout_id"])
            await scout.send(
                f"📄 Transcript of your submission **{rec['name']}** (open the file in a browser).",
                file=discord.File(BytesIO(data), filename=filename),
            )
            delivered = True
        except discord.HTTPException:
            pass  # DMs closed: fine as long as the log channel got it
    if not delivered:
        return False, "I couldn't deliver the transcript (set TRANSCRIPT_CHANNEL_ID or have the scout open DMs), so the channel was left open."

    if rec:
        async with _get_lock():
            if uid in _games:
                _games[uid].update(closed_at=int(time.time()), closed_by=closed_by.id, channel_id=None, message_id=None)
                _save()
    try:
        await channel.delete(reason=f"Submission closed by {closed_by}")
    except discord.HTTPException as e:
        print(f"[submit] couldn't delete #{channel.name}: {e!r}")
        return False, "Transcript saved, but I couldn't delete the channel (check my Manage Channels permission)."
    return True, "Closed."


# ------------------------------------------------------------ /submit-game


@app_commands.command(name="submit-game", description="Submit a game you scouted")
@app_commands.describe(
    link="Roblox game link",
    owner_id="Roblox user ID of the game's owner (for group games: the group owner)",
    deal_type="What the owner is offering",
    proof="Screenshot proof of the stats",
    owner_discord="The owner's Discord (ID, @mention or discord.com/users/ link) for the Owner Discord button",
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
    owner_discord: Optional[str] = None,
    price_usd: Optional[app_commands.Range[int, 1, 100_000_000]] = None,
    percent: Optional[app_commands.Range[int, 1, 100]] = None,
):
    await interaction.response.defer(ephemeral=True)

    async def reply(text: str):
        await interaction.followup.send(text, ephemeral=True)

    # --- cheap input checks first
    owner = parse_owner_id(owner_id)
    if owner is None:
        return await reply("The Owner ID must be a number (the digits in their Roblox profile link).")
    owner_dc = None
    if owner_discord and owner_discord.strip():
        owner_dc = parse_discord_id(owner_discord)
        if owner_dc is None:
            return await reply("I couldn't read that Owner Discord. Use their Discord user ID, an @mention or a discord.com/users/ link.")
    if not is_image(proof):
        return await reply("The proof must be an image (png, jpg, gif or webp).")
    key = deal_type.value
    if key == "revenue_share" and (price_usd is None or percent is None):
        return await reply("For **$[Y] for X%** you must also fill in `price_usd` and `percent`.")
    if key != "revenue_share" and (price_usd is not None or percent is not None):
        return await reply("`price_usd` and `percent` are only for the **$[Y] for X%** deal type.")

    # --- game lookup + owner verification
    try:
        data = await fetch_game_data(link, with_links=True, thumbs=THUMBNAILS)
        game = data["game"]
        owner_name = await verify_owner(game, owner)
    except GameStatsError as e:
        return await reply(str(e))

    uid = str(data["universe_id"])
    rec = {
        "name": game["name"],
        "place_id": str(game["rootPlaceId"]),
        "link": f"https://www.roblox.com/games/{game['rootPlaceId']}",
        "owner_id": owner,
        "owner_name": owner_name,
        "owner_discord_id": owner_dc,
        "deal": deal_text(key, price_usd, percent),
        "scout_id": interaction.user.id,
        "scout_name": str(interaction.user),
        "submitted_at": int(time.time()),
        "channel_id": None,
        "message_id": None,
    }

    # --- claim the game (the lock means two scouts submitting at once can't both get through)
    async with _get_lock():
        existing = _games.get(uid)
        if existing:
            return await reply(
                f"⚠️ **{existing['name']}** was already submitted by <@{existing['scout_id']}> "
                f"<t:{existing['submitted_at']}:R>."
            )
        _games[uid] = rec
        if not _save():
            del _games[uid]
            return await reply("Couldn't save the submission (disk error). Nothing was submitted, try again.")

    # --- open the ticket and post the card; if anything fails, undo everything
    ticket = None
    try:
        ticket = await create_ticket(interaction, uid, game["name"])
        ext = os.path.splitext(proof.filename)[1].lower() or ".png"
        proof_file = await proof.to_file(filename=f"proof{ext}")
        view = SubmissionView(data, proof_file.filename, rec, uid)
        message = await ticket.send(view=view, files=[proof_file], allowed_mentions=discord.AllowedMentions.none())
        view.stop()  # the Close button is handled by the DynamicItem, so no need to keep the view in memory
    except Exception as e:
        if ticket:
            try:
                await ticket.delete(reason="Submission failed")
            except discord.HTTPException:
                pass
        async with _get_lock():
            _games.pop(uid, None)
            _save()
        print(f"[submit] opening ticket for {uid} failed: {e!r}")
        return await reply("Couldn't open the ticket, so the game was NOT saved. Check my permissions or try again.")

    async with _get_lock():
        if uid in _games:
            _games[uid]["channel_id"] = ticket.id
            _games[uid]["message_id"] = message.id
            _save()

    try:
        await message.pin()
        await ticket.send(
            f"{interaction.user.mention} your ticket is open. Chat with staff here, "
            "and hit **Close Submission** at the top when you're done.",
            allowed_mentions=discord.AllowedMentions(users=[interaction.user]),
        )
    except discord.HTTPException:
        pass  # nice-to-have only
    await reply(f"✅ Submitted **{game['name']}**. Your ticket: {ticket.mention}")


# ------------------------------------------------------------- /transcript


@app_commands.command(name="transcript", description="Get a transcript of this submission ticket")
@app_commands.guild_only()
async def transcript(interaction: discord.Interaction):
    uid, rec = rec_for_channel(interaction.channel_id)
    if rec is None:
        return await interaction.response.send_message("Use this inside a submission ticket.", ephemeral=True)
    if not can_manage(interaction.user, rec):
        return await interaction.response.send_message("Only the scout or staff can get the transcript.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    data, count = await build_transcript(interaction.channel)
    if len(data) > interaction.guild.filesize_limit:
        return await interaction.followup.send("That transcript is too big to upload to Discord.", ephemeral=True)
    await interaction.followup.send(
        f"📄 {count} messages saved.",
        file=discord.File(BytesIO(data), filename=f"transcript-{interaction.channel.name}.html"),
        ephemeral=True,
    )


# ------------------------------------------------------------ /remove-game


async def _find_key(text: str) -> Optional[str]:
    """Finds a stored game from a Roblox link, universe ID or place ID."""
    text = text.strip()
    if text in _games:
        return text
    match = PLACE_RE.search(text)
    place = match.group(1) if match else (text if text.isdigit() else None)
    if not place:
        return None
    for key, rec in _games.items():
        if rec["place_id"] == place:
            return key
    # Maybe a different place of the same game: ask Roblox for its universe ID
    try:
        data = await fetch_game_data(f"https://www.roblox.com/games/{place}")
    except GameStatsError:
        return None
    key = str(data["universe_id"])
    return key if key in _games else None


@app_commands.command(name="remove-game", description="Remove a game from the submission database (admin only)")
@app_commands.describe(game="Game link, universe ID or place ID (or pick from the list)")
@app_commands.guild_only()
@admin_only()
async def remove_game(interaction: discord.Interaction, game: str):
    await interaction.response.defer(ephemeral=True)
    key = await _find_key(game)
    if key is None:
        return await interaction.followup.send("That game isn't in the submission database.", ephemeral=True)

    # If its ticket is still open, save the transcript and close it first (the game stays in the
    # database if that fails, so nothing is lost).
    rec = _games.get(key)
    ticket_note = ""
    if rec and rec.get("channel_id"):
        try:
            channel = await _get_channel(interaction.client, rec["channel_id"])
        except discord.HTTPException:
            channel = None
        if channel is not None:
            ok, note = await close_ticket(interaction.client, channel, interaction.user, key)
            if not ok:
                return await interaction.followup.send(f"⚠️ {note} Nothing was removed.", ephemeral=True)
            ticket_note = "Its ticket was closed and the transcript saved. "

    async with _get_lock():
        rec = _games.pop(key, None)
        if rec is None:
            return await interaction.followup.send("That game was just removed already.", ephemeral=True)
        if not _save():
            _games[key] = rec
            return await interaction.followup.send("Couldn't save the change (disk error). Nothing was removed.", ephemeral=True)

    await interaction.followup.send(
        f"🗑️ Removed **{rec['name']}** (submitted by <@{rec['scout_id']}>). {ticket_note}It can be submitted again.",
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


@remove_game.autocomplete("game")
async def remove_game_autocomplete(interaction: discord.Interaction, current: str):
    if not is_admin(interaction.user.id):
        return []
    current = current.lower().strip()
    out = []
    for uid, rec in reversed(list(_games.items())):  # newest first
        if not current or current in rec["name"].lower() or current in uid:
            out.append(app_commands.Choice(name=f"{rec['name']} ({uid})"[:100], value=uid))
        if len(out) == 25:
            break
    return out


def register_submission_commands(bot):
    bot.add_dynamic_items(CloseSubmissionButton)  # keeps Close buttons working after a restart
    bot.tree.add_command(submit_game)
    bot.tree.add_command(remove_game)
    bot.tree.add_command(transcript)
