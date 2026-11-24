"""Scout game submissions: /submit-game for scouts, /remove-game for the bot admin only.

Every submission opens a private ticket channel named after the game. The card at the top has
Game link / Creator Dashboard / Owner Discord / Close Submission buttons. Closing (or /remove-game) saves a transcript
(a PDF or tall images drawn by transcripts.py, nothing is hosted) to the #scout-transcripts channel
and DMs it to the scout before the channel is deleted.

Ticket channels go into the existing "tickets" category; when it is full (50 channels) a new
numbered category is created, and the first category is always filled first.

Submitted games are stored permanently in submitted_games.json (keyed by Roblox universe ID, so
two different place links of the same game count as the same game).

A submitted game is also "claimed" in claims.py (its Messaged button is greyed out everywhere) until
its ticket is closed or the game is removed.
"""

import asyncio
import json
import os
import re
import time
import traceback
from io import BytesIO
from typing import Optional

import discord
from discord import app_commands

import claims
from transcripts import Transcript, build_transcript
from utils import (
    MAX_FILES_PER_MESSAGE,
    PLACE_RE,
    THUMBNAILS,
    GameStatsError,
    GameView,
    fetch_game_data,
    get_emoji,
    is_image,
    safe_ext,
)

# ------------------------------------------------------------------ config

ADMIN_ID = 1546479900377223240  # <- YOUR Discord user ID (the only person who can use admin commands)
SCOUT_ROLE_ID = 1574388698403835986  # role allowed to use /submit-game (0 = everyone; the admin can always use it)
STAFF_ROLE_ID = 1573289357123784835  # role that can see every ticket and close them (0 = only the admin / Manage Channels)
# Ticket categories: every category whose name contains this text (any capitals) is a ticket category.
# New tickets go into the first one (top to bottom) that has room; if all are full a new one is made
# ("Tickets 2", "Tickets 3", ...). If none exists yet, "Tickets" is created.
TICKET_CATEGORY_NAME = "tickets"
MAX_CHANNELS_PER_CATEGORY = 50  # Discord's limit
# Transcripts are posted in the text channel with this name (found by name, so no ID is needed).
TRANSCRIPT_CHANNEL_NAME = "scout-transcripts"
TRANSCRIPT_CHANNEL_ID = 0  # optional: set an ID to force one specific channel instead of searching by name
TRANSCRIPT_FORMAT = "pdf"  # "pdf" = one PDF file, "image" = very tall PNG image(s)
CLOSE_REASON = "Submission closed"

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


def _restore(uid: str, previous: Optional[dict]):
    """Undo a claim: put back the record that was there before (a closed submission), or remove it."""
    if previous is None:
        _games.pop(uid, None)
    else:
        _games[uid] = previous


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


DISCORD_EPOCH_MS = 1_420_070_400_000  # Discord IDs are "snowflakes": the first 42 bits are ms since 2015-01-01
DISCORD_ID_MIN_DIGITS, DISCORD_ID_MAX_DIGITS = 17, 20  # real user IDs today have 17-19 digits


def parse_discord_id(text: str) -> Optional[int]:
    """A Discord user ID (17-20 digits), a <@mention> or a discord.com/users/ID link -> the ID.
    Besides the digit count, the ID must decode to a date between 2015 and now (so random numbers fail)."""
    text = (text or "").strip()
    digits = rf"\d{{{DISCORD_ID_MIN_DIGITS},{DISCORD_ID_MAX_DIGITS}}}"
    m = re.fullmatch(rf"<@!?({digits})>|({digits})", text) or re.search(rf"discord(?:app)?\.com/users/({digits})", text)
    if not m:
        return None
    value = int(next(g for g in m.groups() if g))
    created_ms = (value >> 22) + DISCORD_EPOCH_MS
    if value >= 1 << 64 or created_ms > time.time() * 1000 + 86_400_000:
        return None
    return value


def discord_id_problem(text: str) -> str:
    """Why `text` isn't a Discord ID, in words a scout understands."""
    text = (text or "").strip()
    if text.isdigit():
        if len(text) < DISCORD_ID_MIN_DIGITS:
            return (
                f"`{text}` has only {len(text)} digits. A Discord user ID has {DISCORD_ID_MIN_DIGITS}-"
                f"{DISCORD_ID_MAX_DIGITS} digits (that looks like a Roblox ID, which is not what I need here)."
            )
        if len(text) > DISCORD_ID_MAX_DIGITS:
            return f"`{text[:30]}` has {len(text)} digits. A Discord user ID has {DISCORD_ID_MIN_DIGITS}-{DISCORD_ID_MAX_DIGITS} digits."
        return f"`{text}` isn't a real Discord ID (it doesn't decode to a valid date). Copy it again with Developer Mode on."
    return (
        "That isn't a Discord user ID. Turn on Developer Mode, right-click the owner, choose **Copy User ID** "
        f"and paste the {DISCORD_ID_MIN_DIGITS}-{DISCORD_ID_MAX_DIGITS} digit number (an @mention or discord.com/users/ link also works)."
    )


def roblox_owner(data: dict):
    """(Roblox user id, name) of the game's owner as Roblox reports it (the creator, or the group's
    owner for group games). Information only: it is NOT compared with anything the scout typed."""
    owner = (data.get("links") or {}).get("owner")
    if not owner:
        return None, None
    m = re.search(r"/users/(\d+)/", owner.get("url") or "")
    return (int(m.group(1)) if m else None), owner.get("name")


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


STALE_CLAIM_SECONDS = 300  # a claim that never got a ticket (bot crashed mid-submit) is released after this long


def is_open(rec: dict, guild=None) -> bool:
    """True while the submission still blocks new ones: its ticket is open (or being opened).
    Closed tickets don't block, and neither does a ticket whose channel was deleted by hand or whose
    claim never turned into a channel (so a game can never get stuck forever)."""
    if rec.get("closed_at"):
        return False
    channel_id = rec.get("channel_id")
    if channel_id is None:  # claimed, ticket still being created
        return time.time() - rec.get("submitted_at", 0) < STALE_CLAIM_SECONDS
    return guild is None or guild.get_channel(channel_id) is not None


def _history_entry(rec: dict) -> dict:
    return {
        "scout_id": rec.get("scout_id"),
        "submitted_at": rec.get("submitted_at"),
        "closed_at": rec.get("closed_at"),
        "closed_by": rec.get("closed_by"),
        "deal": rec.get("deal"),
    }


def rec_for_channel(channel_id: int):
    for uid, rec in _games.items():
        if rec.get("channel_id") == channel_id:
            return uid, rec
    return None, None


async def _get_channel(client, channel_id: int):
    return client.get_channel(channel_id) or await client.fetch_channel(channel_id)


def find_transcript_channel(guild) -> Optional[discord.TextChannel]:
    """The #scout-transcripts channel: TRANSCRIPT_CHANNEL_ID if set, else found by name
    (an exact match first, then any text channel whose name contains it, e.g. "📄│scout-transcripts")."""
    if TRANSCRIPT_CHANNEL_ID:
        found = guild.get_channel(TRANSCRIPT_CHANNEL_ID)
        if found is not None:
            return found
    want = TRANSCRIPT_CHANNEL_NAME.lower().lstrip("#")
    partial = None
    for ch in guild.text_channels:
        name = ch.name.lower()
        if name == want:
            return ch
        if partial is None and want in name:
            partial = ch
    return partial


_category_lock = None


def _get_category_lock() -> asyncio.Lock:
    global _category_lock
    if _category_lock is None:
        _category_lock = asyncio.Lock()
    return _category_lock


def ticket_categories(guild) -> list:
    """All ticket categories, top to bottom."""
    want = TICKET_CATEGORY_NAME.lower()
    return sorted((c for c in guild.categories if want in c.name.lower()), key=lambda c: c.position)


async def pick_ticket_category(guild, force_new: bool = False) -> Optional[discord.CategoryChannel]:
    """The first ticket category with room. If every one is full (or none exists) a new one is made
    right below the last one. Returns None only if a category can't be created (then no category is used)."""
    cats = ticket_categories(guild)
    if not force_new:
        for cat in cats:
            if len(cat.channels) < MAX_CHANNELS_PER_CATEGORY:
                return cat
    try:
        if cats:
            base = re.sub(r"\s*\d+\s*$", "", cats[0].name).strip() or cats[0].name
            taken = {c.name.lower() for c in guild.categories}
            n = len(cats) + 1
            while f"{base} {n}".lower() in taken:
                n += 1
            return await guild.create_category(
                f"{base} {n}",
                overwrites=cats[0].overwrites,
                position=cats[-1].position + 1,
                reason="Ticket category full, making the next one",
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
        print(f"[submit] couldn't create a ticket category: {e!r}")
        return None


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
        # Acknowledge FIRST: Discord shows "didn't respond in time" if there is no answer within 3 seconds.
        await interaction.response.defer(ephemeral=True)
        rec = _games.get(self.uid)
        if rec is None or rec.get("channel_id") != interaction.channel_id:
            return await interaction.followup.send("This submission is no longer open.", ephemeral=True)
        if not can_manage(interaction.user, rec):
            return await interaction.followup.send(
                "Only the scout who submitted this, or staff, can close it.", ephemeral=True
            )
        await interaction.followup.send(
            "Close this submission? A transcript is saved first, then the channel is deleted.",
            view=ConfirmClose(self.uid),
            ephemeral=True,
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        # Without this a crash in the callback is invisible and the user only sees "didn't respond in time".
        print(f"[submit] close button crashed: {error!r}")
        traceback.print_exception(type(error), error, error.__traceback__)
        text = "Something went wrong closing this submission. Check the bot console."
        try:
            if interaction.response.is_done():
                await interaction.followup.send(text, ephemeral=True)
            else:
                await interaction.response.send_message(text, ephemeral=True)
        except discord.HTTPException:
            pass


class ConfirmClose(discord.ui.View):
    def __init__(self, uid: str):
        super().__init__(timeout=60)
        self.uid = uid

    async def on_error(self, interaction: discord.Interaction, error: Exception, item) -> None:
        print(f"[submit] close confirmation crashed: {error!r}")
        traceback.print_exception(type(error), error, error.__traceback__)
        try:
            if interaction.response.is_done():
                await interaction.followup.send("Something went wrong. Check the bot console.", ephemeral=True)
            else:
                await interaction.response.send_message("Something went wrong. Check the bot console.", ephemeral=True)
        except discord.HTTPException:
            pass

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
    Top row: Game link | Creator Dashboard | Owner Discord | Close Submission."""

    def __init__(self, data: dict, proof_name: str, rec: dict, uid: str):
        super().__init__(data, [], detailed=True, claimed=True)  # the proof lives in the top container, not with the thumbnails

        row = [
            discord.ui.Button(
                style=discord.ButtonStyle.link, label="Game Link", url=rec["link"], emoji=get_emoji("roblox")
            )
        ]
        row.append(
            discord.ui.Button(
                style=discord.ButtonStyle.link,
                label="Creator Dashboard",
                url=f"https://create.roblox.com/dashboard/creations/experiences/{uid}/overview",  # uid = universe ID
                emoji=get_emoji("roblox"),
            )
        )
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

        if rec.get("owner_id"):
            owner = (
                f"**Roblox Owner:** [{discord.utils.escape_markdown(rec.get('owner_name') or 'Owner')}]"
                f"(https://www.roblox.com/users/{rec['owner_id']}/profile)"
            )
        else:
            owner = "**Roblox Owner:** unknown"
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


def _files(t: Transcript) -> list:
    """Fresh discord.File objects (a File can only be sent once, and we send to two places)."""
    return [discord.File(BytesIO(data), filename=name) for name, data in t.files]


class TranscriptView(discord.ui.LayoutView):
    """The 'Ticket Closed' card posted in #scout-transcripts, with the transcript attached."""

    def __init__(self, rec: Optional[dict], channel_name: str, closed_by, t: Transcript, reason: str, names: list):
        super().__init__()
        opened = int(t.opened_at.timestamp()) if t.opened_at else int(t.closed_at.timestamp())
        lines = [f"## 🧾 Ticket Closed", f"**Ticket Name**\n{discord.utils.escape_markdown(channel_name)}"]
        if rec:
            lines.append(f"**Ticket Author**\n<@{rec['scout_id']}>")
        lines.append(f"**Closed By**\n{closed_by.mention}")
        lines.append(f"**Open Date**\n<t:{opened}:f>")
        lines.append(f"**Close Date**\n<t:{int(t.closed_at.timestamp())}:f>")
        if rec:
            lines.append(f"**Game**\n{discord.utils.escape_markdown(rec['name'])} • {rec['deal']}\n{rec['link']}")
        lines.append(f"**Ticket Close Reason**\n{reason}")
        counts = sorted(t.authors.items(), key=lambda kv: (not kv[1][2], -kv[1][1]))  # staff first, then busiest
        if counts:
            rows = [f"[ {n} ] - <@{uid}>" for uid, (_name, n, _staff) in counts[:15]]
            lines.append(f"**Message Count** ({t.count} total)\n" + "\n".join(rows))
        container = discord.ui.Container(discord.ui.TextDisplay("\n".join(lines)), accent_colour=discord.Colour(0xF1C40F))
        if t.kind == "image":
            container.add_item(discord.ui.MediaGallery(*[discord.MediaGalleryItem(f"attachment://{n}") for n in names[:10]]))
        else:
            container.add_item(discord.ui.File(f"attachment://{names[0]}"))
        self.add_item(container)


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

    async def make(category):
        return await guild.create_text_channel(
            name=ticket_name(game_name, uid),
            category=category,
            overwrites=overwrites,
            topic=f"Game submission • universe {uid} • scout {interaction.user.id}",
            reason=f"Game submission by {interaction.user}",
        )

    # One at a time, so two scouts submitting together can't both take the last free slot.
    async with _get_category_lock():
        category = await pick_ticket_category(guild)
        try:
            return await make(category)
        except discord.HTTPException as e:
            if category is None or e.status != 400:
                raise
            # our count of the category was out of date and it really is full: use the next one
            return await make(await pick_ticket_category(guild, force_new=True))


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
    guild = channel.guild
    try:
        t = await build_transcript(
            channel,
            staff_role_id=STAFF_ROLE_ID,
            admin_id=ADMIN_ID,
            closed_by=closed_by,
            reason=CLOSE_REASON,
            fmt=TRANSCRIPT_FORMAT,
            size_limit=int(guild.filesize_limit * 0.9),
        )
    except ValueError:
        return False, "The transcript is too big to upload to Discord, so the channel was left open."
    except Exception as e:
        print(f"[submit] transcript for #{channel.name} failed: {e!r}")
        return False, "Couldn't build the transcript, so the channel was left open."

    names = [name for name, _ in t.files]
    delivered = False
    log = find_transcript_channel(guild)
    if log is None:
        print(f"[submit] no channel named #{TRANSCRIPT_CHANNEL_NAME} found in {guild.name}")
    else:
        try:
            chunks = [_files(t)[i : i + MAX_FILES_PER_MESSAGE] for i in range(0, len(names), MAX_FILES_PER_MESSAGE)]
            await log.send(
                view=TranscriptView(rec, channel.name, closed_by, t, CLOSE_REASON, names),
                files=chunks[0],
                allowed_mentions=discord.AllowedMentions.none(),
            )
            for extra in chunks[1:]:  # more than 10 image parts: the rest follow in plain messages
                await log.send(files=extra)
            delivered = True
        except Exception as e:
            print(f"[submit] couldn't post transcript to #{log.name}: {e!r}")
    if rec:
        try:
            scout = await client.fetch_user(rec["scout_id"])
            files = _files(t)
            await scout.send(
                f"📄 Transcript of your submission **{rec['name']}**.", files=files[:MAX_FILES_PER_MESSAGE]
            )
            delivered = True
        except discord.HTTPException:
            pass  # DMs closed: fine as long as the log channel got it
    if not delivered:
        return False, (
            f"I couldn't deliver the transcript (make a text channel called #{TRANSCRIPT_CHANNEL_NAME} "
            "that I can post in, or have the scout open DMs), so the channel was left open."
        )

    if rec:
        async with _get_lock():
            if uid in _games:
                _games[uid].update(closed_at=int(time.time()), closed_by=closed_by.id, channel_id=None, message_id=None)
                _save()
        await claims.release(uid)  # the game can be messaged again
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

    # --- cheap input checks first
    owner_dc = parse_discord_id(owner_id)
    if owner_dc is None:
        return await reply(discord_id_problem(owner_id))
    if not is_image(proof):
        return await reply("The proof must be an image (png, jpg, gif or webp).")
    key = deal_type.value
    if key == "revenue_share" and (price_usd is None or percent is None):
        return await reply("For **$[Y] for X%** you must also fill in `price_usd` and `percent`.")
    if key != "revenue_share" and (price_usd is not None or percent is not None):
        return await reply("`price_usd` and `percent` are only for the **$[Y] for X%** deal type.")

    # --- game lookup (no owner check: Roblox can't tell us anything about someone's Discord account)
    try:
        data = await fetch_game_data(link, with_links=True, thumbs=THUMBNAILS)
    except GameStatsError as e:
        return await reply(str(e))
    game = data["game"]

    # --- does that Discord account really exist? (a well-formed ID can still belong to nobody)
    try:
        await interaction.client.fetch_user(owner_dc)
    except discord.NotFound:
        return await reply(f"No Discord account exists with the ID `{owner_dc}`. Double-check the Owner ID.")
    except discord.HTTPException:
        pass  # Discord hiccup: the ID is well-formed, so don't block the submission on it
    roblox_id, roblox_name = roblox_owner(data)

    uid = str(data["universe_id"])
    rec = {
        "name": game["name"],
        "place_id": str(game["rootPlaceId"]),
        "link": f"https://www.roblox.com/games/{game['rootPlaceId']}",
        "owner_id": roblox_id,  # the Roblox owner, as Roblox reports it (may be None)
        "owner_name": roblox_name,
        "owner_discord_id": owner_dc,  # the Discord owner, as given by the scout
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
        if existing and is_open(existing, interaction.guild):
            where = f" Ticket: <#{existing['channel_id']}>." if existing.get("channel_id") else ""
            return await reply(
                f"⚠️ **{existing['name']}** was already submitted by <@{existing['scout_id']}> "
                f"<t:{existing['submitted_at']}:R>.{where}"
            )
        # No record, or its ticket was closed: the game can be submitted again. Keep the old ones as history.
        if existing:
            rec["history"] = (existing.get("history") or [])[-19:] + [_history_entry(existing)]
        _games[uid] = rec
        if not _save():
            _restore(uid, existing)
            return await reply("Couldn't save the submission (disk error). Nothing was submitted, try again.")

    # --- open the ticket and post the card; if anything fails, undo everything
    ticket = None
    try:
        ticket = await create_ticket(interaction, uid, game["name"])
        proof_file = await proof.to_file(filename=f"proof{safe_ext(proof.filename)}")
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
            _restore(uid, existing)
            _save()
        print(f"[submit] opening ticket for {uid} failed: {e!r}")
        return await reply("Couldn't open the ticket, so the game was NOT saved. Check my permissions or try again.")

    async with _get_lock():
        if uid in _games:
            _games[uid]["channel_id"] = ticket.id
            _games[uid]["message_id"] = message.id
            _save()
    await claims.claim_for_ticket(uid, interaction.user.id, ticket.id)  # locks the game until the ticket closes

    try:
        await message.pin()
        await ticket.send(
            f"{interaction.user.mention}, please submit stats (log the game) with `/log`. "
            "Let's hope for GC and keep up the good work! ^ ^",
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
    try:
        t = await build_transcript(
            interaction.channel,
            staff_role_id=STAFF_ROLE_ID,
            admin_id=ADMIN_ID,
            closed_by=interaction.user,
            reason="Transcript requested (ticket still open)",
            fmt=TRANSCRIPT_FORMAT,
            size_limit=int(interaction.guild.filesize_limit * 0.9),
        )
    except ValueError:
        return await interaction.followup.send("That transcript is too big to upload to Discord.", ephemeral=True)
    except Exception as e:
        print(f"[submit] /transcript failed: {e!r}")
        return await interaction.followup.send("Couldn't build the transcript.", ephemeral=True)
    await interaction.followup.send(
        f"📄 {t.count} messages saved.", files=_files(t)[:MAX_FILES_PER_MESSAGE], ephemeral=True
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
    await claims.release(key)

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
