"""/claim and /mark: scouts claim a game they are contacting, and the claim is posted as a card in the claims channel.

    /claim  game link + the owner's Discord ID + a screenshot of your DM with the owner (proof). One claim per game:
            if somebody already claimed it, the command only says who.
    /mark   changes a claim's status (Missing, Negotiating, Acquisition Successful). The card in the claims channel
            is edited to match.
"""

import time
from typing import Optional

import discord
from discord import app_commands

import database as db
import feeds
from feeds import PLACE_RE, GameStatsError, fetch_game_basic, get_emoji, scouts_only
from tickets import can_manage, discord_id_problem, is_image, parse_discord_id, safe_ext

CLAIMS_CHANNEL_ID = 1579056094343331890  # the claim cards are posted here

# status key -> (label, card colour)
STATUSES = {
    "claimed": ("📌 Claimed", 0x5865F2),
    "negotiating": ("💬 Negotiating (in GC)", 0xFEE75C),
    "successful": ("✅ Acquisition Successful (deal went through)", 0x57F287),
    "missing": ("❌ Missing (not contactable)", 0xED4245),
}
MARK_CHOICES = [
    app_commands.Choice(name="Missing (not contactable)", value="missing"),
    app_commands.Choice(name="Acquisition Successful (deal went through)", value="successful"),
    app_commands.Choice(name="Negotiating (in GC)", value="negotiating"),
]


def _esc(text) -> str:
    return discord.utils.escape_markdown(str(text or ""))


def _game_link(rec: dict) -> str:
    return f"https://www.roblox.com/games/{rec['place_id']}"


def scout_display_name(guild: Optional[discord.Guild], rec: dict) -> str:
    """The scout's current server nickname if they are still here, else the name saved when they claimed."""
    member = guild.get_member(rec["scout_id"]) if guild else None
    return member.display_name if member else rec["scout_name"]


class ClaimView(discord.ui.LayoutView):
    """The claim card (Components V2): game, scout, owner, status, proof screenshot and link buttons."""

    def __init__(self, rec: dict, proof_name: str, scout_name: str, marked_by: str = ""):
        super().__init__()
        uid = rec["uid"]
        label, colour = STATUSES.get(rec["status"], STATUSES["claimed"])
        link = lambda text, url, emoji: discord.ui.Button(style=discord.ButtonStyle.link, label=text, url=url, emoji=get_emoji(emoji))
        row = [
            link("Game Link", _game_link(rec), "roblox"),
            link("Creator Dashboard", f"https://create.roblox.com/dashboard/creations/experiences/{uid}/overview", "roblox"),
            link("Owner Discord", f"https://discord.com/users/{rec['owner_discord_id']}", "discord"),
        ]
        roblox_owner = (
            f"[{_esc(rec.get('owner_name') or 'Owner')}](https://www.roblox.com/users/{rec['owner_id']}/profile)"
            if rec.get("owner_id") else _esc(rec.get("owner_name")) or "unknown"
        )
        lines = [
            f"**Scout:** <@{rec['scout_id']}> ({_esc(scout_name)})",
            f"**Owner Discord:** <@{rec['owner_discord_id']}> (`{rec['owner_discord_id']}`)",
            f"**Roblox Owner:** {roblox_owner}",
            f"**Status:** {label}",
            f"**Claimed:** <t:{rec['claimed_at']}:R>",
        ]
        if rec.get("status_at") and rec["status"] != "claimed":
            lines.append(f"**Updated:** <t:{rec['status_at']}:R>" + (f" by {marked_by}" if marked_by else ""))
        self.add_item(discord.ui.Container(
            discord.ui.TextDisplay(f"## 🎮 {_esc(rec['name'])}\n-# Game claim"),
            discord.ui.TextDisplay("\n".join(lines)),
            discord.ui.MediaGallery(discord.MediaGalleryItem(f"attachment://{proof_name}", description="Proof")),
            discord.ui.Separator(spacing=discord.SeparatorSpacing.small),
            discord.ui.ActionRow(*row),
            accent_colour=discord.Colour(colour),
        ))


def _already_claimed_text(guild, rec: dict) -> str:
    label = STATUSES.get(rec["status"], STATUSES["claimed"])[0]
    return f"⚠️ Game already claimed by **{_esc(scout_display_name(guild, rec))}** <t:{rec['claimed_at']}:R> · {label}"


async def _claims_channel(client) -> Optional[discord.abc.Messageable]:
    channel = client.get_channel(CLAIMS_CHANNEL_ID)
    if channel is None:
        try:
            channel = await client.fetch_channel(CLAIMS_CHANNEL_ID)
        except discord.HTTPException:
            return None
    return channel


def _owner_of(game: dict):
    """(Roblox id, name) of the game's creator as Roblox reports it (a user or a group)."""
    creator = game.get("creator") or {}
    return creator.get("id"), creator.get("name")


@app_commands.command(name="claim", description="Claim a game you are contacting")
@app_commands.describe(
    link="Roblox game link",
    owner_id="The game owner's DISCORD user ID (17-20 digits; an @mention or discord.com/users/ link also works)",
    proof="Screenshot of your DM with the owner",
)
@app_commands.guild_only()
@app_commands.checks.cooldown(1, 5.0)
@scouts_only()
async def claim_command(interaction: discord.Interaction, link: str, owner_id: str, proof: discord.Attachment):
    await interaction.response.defer(ephemeral=True)

    async def reply(text: str):
        await interaction.followup.send(text, ephemeral=True)

    guild = interaction.guild
    # instant check from the link alone (no Roblox request needed): is this game already claimed?
    if (m := PLACE_RE.search(link or "")) and (existing := await db.claim_by_place(int(m.group(1)))):
        return await reply(_already_claimed_text(guild, existing))
    if (owner_dc := parse_discord_id(owner_id)) is None:
        return await reply(discord_id_problem(owner_id))
    if not is_image(proof):
        return await reply("The proof must be an image (png, jpg, gif or webp).")

    try:
        game = await fetch_game_basic(link)
    except GameStatsError as e:
        return await reply(str(e))
    try:  # a well-formed id can still belong to nobody
        await interaction.client.fetch_user(owner_dc)
    except discord.NotFound:
        return await reply(f"No Discord account exists with the ID `{owner_dc}`. Double-check the Owner ID.")
    except discord.HTTPException:
        pass  # Discord hiccup: don't block the claim on it

    uid = int(game["id"])
    roblox_id, roblox_name = _owner_of(game)
    rec = {
        "uid": uid, "name": game["name"], "place_id": int(game["rootPlaceId"]), "owner_discord_id": owner_dc,
        "owner_id": roblox_id if (game.get("creator") or {}).get("type") == "User" else None,
        "owner_name": roblox_name, "scout_id": interaction.user.id, "scout_name": interaction.user.display_name,
        "claimed_at": int(time.time()), "status": "claimed", "status_at": None,
    }
    if existing := await db.begin_claim(rec):  # one atomic write: two scouts at once can't both get through
        return await reply(_already_claimed_text(guild, existing))

    try:  # post the card; if anything fails the claim is undone, so nothing stays blocked for nothing
        channel = await _claims_channel(interaction.client)
        if channel is None:
            raise RuntimeError(f"claims channel {CLAIMS_CHANNEL_ID} not found")
        proof_file = await proof.to_file(filename=f"proof{safe_ext(proof.filename)}")
        view = ClaimView(rec, proof_file.filename, interaction.user.display_name)
        message = await channel.send(view=view, files=[proof_file], allowed_mentions=discord.AllowedMentions.none())
        view.stop()  # only link buttons: nothing to listen for
    except Exception as e:
        await db.abort_claim(uid)
        print(f"[claims] posting the claim for {uid} failed: {e!r}")
        return await reply("Couldn't post the claim, so the game was NOT claimed. Check my permissions in the claims channel or try again.")

    await db.attach_claim_message(uid, channel.id, message.id)
    await reply(f"✅ Claimed **{_esc(game['name'])}**: {message.jump_url}")


async def _find_claim(text: str) -> Optional[dict]:
    """A claim from what /mark was given: an id from the list, a name, or a Roblox link."""
    text = text.strip()
    if text.isdigit() and len(text) <= 18:
        return await db.claim(int(text))
    if m := PLACE_RE.search(text):
        return await db.claim_by_place(int(m.group(1)))
    if rows := await db.find_claims(text, limit=2):
        exact = [r for r in rows if r["name"].lower() == text.lower()]
        if len(rows) == 1 or exact:
            return await db.claim((exact or rows)[0]["uid"])
    return None


async def _refresh_card(interaction: discord.Interaction, rec: dict, marked_by: str) -> bool:
    """Edits the claim card to the new status. If the card was deleted, a new one is posted. False if neither worked."""
    client, guild = interaction.client, interaction.guild
    name = scout_display_name(guild, rec)
    channel = await _claims_channel(client)
    if channel is None:
        return False
    message = None
    if rec.get("message_id"):
        try:
            message = await channel.fetch_message(rec["message_id"])
        except discord.NotFound:
            message = None
        except discord.HTTPException:
            return False
    if message is not None and message.attachments:
        view = ClaimView(rec, message.attachments[0].filename, name, marked_by)
        try:
            await message.edit(view=view, attachments=message.attachments, allowed_mentions=discord.AllowedMentions.none())
            view.stop()
            return True
        except discord.HTTPException as e:
            print(f"[claims] editing the card of {rec['uid']} failed: {e!r}")
            return False
    return False  # the card (or its proof image) is gone: the status is saved anyway


@app_commands.command(name="mark", description="Mark a claimed game: missing, acquisition successful or negotiating")
@app_commands.describe(game="Pick one of your claimed games, or paste its Roblox link", status="The new status")
@app_commands.choices(status=MARK_CHOICES)
@app_commands.guild_only()
@app_commands.checks.cooldown(1, 3.0)
@scouts_only()
async def mark_command(interaction: discord.Interaction, game: str, status: app_commands.Choice[str]):
    await interaction.response.defer(ephemeral=True)
    rec = await _find_claim(game)
    if rec is None:
        return await interaction.followup.send("I couldn't find that claimed game. Pick it from the list, or paste its Roblox link.", ephemeral=True)
    if not can_manage(interaction.user, rec):
        return await interaction.followup.send(
            f"Only **{_esc(scout_display_name(interaction.guild, rec))}** (who claimed it) or staff can change this game's status.", ephemeral=True
        )
    label = STATUSES[status.value][0]
    if rec["status"] == status.value:
        return await interaction.followup.send(f"**{_esc(rec['name'])}** is already marked {label}.", ephemeral=True)

    await db.set_claim_status(rec["uid"], status.value, interaction.user.id)
    rec = await db.claim(rec["uid"]) or rec
    shown = await _refresh_card(interaction, rec, interaction.user.mention)
    note = "" if shown else "\n⚠️ The status is saved, but I couldn't update the card in the claims channel."
    await interaction.followup.send(f"Marked **{_esc(rec['name'])}** as {label}.{note}", ephemeral=True)


@mark_command.autocomplete("game")
async def _mark_games(interaction: discord.Interaction, current: str):
    if not feeds.is_scout(interaction.user):
        return []
    # staff and the admin see every claim, everyone else only their own
    own_only = None if can_manage(interaction.user, None) else interaction.user.id
    rows = await db.find_claims(current, own_only)
    return [app_commands.Choice(name=f"{r['name']} · {STATUSES.get(r['status'], STATUSES['claimed'])[0]}"[:100], value=str(r["uid"])) for r in rows]


def register(bot):
    for cmd in (claim_command, mark_command):
        bot.tree.add_command(cmd)
