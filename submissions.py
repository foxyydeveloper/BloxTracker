"""Scout game submissions: /submit-game for scouts, /remove-game for the bot admin only.

Submitted games are stored permanently in submitted_games.json (keyed by Roblox universe ID, so
two different place links of the same game count as the same game).
"""

import asyncio
import json
import os
import re
import time
from typing import Optional

import discord
from discord import app_commands

import utils
from utils import PLACE_RE, THUMBNAILS, GameStatsError, GameView, fetch_game_data, is_image

# ------------------------------------------------------------------ config

ADMIN_ID = 0  # <- YOUR Discord user ID (the only person who can use admin commands)
SUBMIT_CHANNEL_ID = 0  # channel where submissions are posted (0 = the channel /submit-game was used in)
SCOUT_ROLE_ID = 0  # role allowed to use /submit-game (0 = everyone; the admin can always use it)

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


class SubmissionView(GameView):
    """The normal game card (stats, proof + screenshots, links) with the submission details on top."""

    def __init__(self, data: dict, proof_name: str, rec: dict):
        super().__init__(data, [proof_name], detailed=True)
        info = discord.ui.Container(
            discord.ui.TextDisplay(
                "\n".join(
                    [
                        "📥 **New game submission**",
                        f"**Scout:** <@{rec['scout_id']}>",
                        f"**Owner:** [{rec['owner_name']}](https://www.roblox.com/users/{rec['owner_id']}/profile)"
                        f" (`{rec['owner_id']}`)",
                        f"**Deal:** {rec['deal']}",
                        f"**Submitted:** <t:{rec['submitted_at']}:R>",
                    ]
                )
            )
        )
        rest = list(self.children)
        self.clear_items()
        self.add_item(info)
        for item in rest:
            self.add_item(item)


# ------------------------------------------------------------ /submit-game


@app_commands.command(name="submit-game", description="Submit a game you scouted")
@app_commands.describe(
    link="Roblox game link",
    owner_id="Roblox user ID of the game's owner (for group games: the group owner)",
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
    owner = parse_owner_id(owner_id)
    if owner is None:
        return await reply("The Owner ID must be a number (the digits in their Roblox profile link).")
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

    # --- post it; if that fails, release the claim so the game can be submitted again
    try:
        channel = interaction.channel
        if SUBMIT_CHANNEL_ID:
            channel = interaction.client.get_channel(SUBMIT_CHANNEL_ID) or await interaction.client.fetch_channel(
                SUBMIT_CHANNEL_ID
            )
        ext = os.path.splitext(proof.filename)[1].lower() or ".png"
        proof_file = await proof.to_file(filename=f"proof{ext}")
        message = await channel.send(
            view=SubmissionView(data, proof_file.filename, rec),
            files=[proof_file],
            allowed_mentions=discord.AllowedMentions.none(),
        )
    except Exception as e:
        async with _get_lock():
            _games.pop(uid, None)
            _save()
        print(f"[submit] posting {uid} failed: {e!r}")
        return await reply("Couldn't post the submission, so it was NOT saved. Try again or tell the admin.")

    async with _get_lock():
        if uid in _games:
            _games[uid]["channel_id"] = message.channel.id
            _games[uid]["message_id"] = message.id
            _save()
    await reply(f"✅ Submitted **{game['name']}** in {message.channel.mention}.")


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

    async with _get_lock():
        rec = _games.pop(key, None)
        if rec is None:
            return await interaction.followup.send("That game was just removed already.", ephemeral=True)
        if not _save():
            _games[key] = rec
            return await interaction.followup.send("Couldn't save the change (disk error). Nothing was removed.", ephemeral=True)

    # Best effort: delete the scout's post too, so the old card doesn't linger next to a fresh resubmission
    deleted = False
    if rec.get("channel_id") and rec.get("message_id"):
        try:
            channel = interaction.client.get_channel(rec["channel_id"]) or await interaction.client.fetch_channel(
                rec["channel_id"]
            )
            await channel.get_partial_message(rec["message_id"]).delete()
            deleted = True
        except discord.HTTPException:
            pass
    await interaction.followup.send(
        f"🗑️ Removed **{rec['name']}** (submitted by <@{rec['scout_id']}>). It can be submitted again. "
        + ("The original post was deleted too." if deleted else "I couldn't delete the original post, remove it by hand if needed."),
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
    bot.tree.add_command(submit_game)
    bot.tree.add_command(remove_game)
