"""GC (group chat) tracker.

    /gc-invite  (Executives) DMs someone a group chat invite for a studio, as a card with a Join button, and saves it.
    /gc-list    Scouts see the invites sent to them, Executives see all of them.

Only real Discord invite links are accepted, so the button can never lead anywhere else.
"""

import time
from typing import Optional

import discord
from discord import app_commands

import database as db
from claims import KNOWN_STUDIOS, clean_studio, executives_only, is_executive
from feeds import DISCORD_RE

COMMANDS = ("gc-invite", "gc-list")  # Executives may use these without the scout role
NO_MENTIONS = discord.AllowedMentions.none()


def invite_url(text: str) -> Optional[str]:
    """'discord.gg/abc' or 'https://discord.com/invite/abc' -> the canonical link; None for anything else."""
    match = DISCORD_RE.fullmatch((text or "").strip().rstrip("/"))
    return f"https://discord.gg/{match[1]}" if match else None


class InviteView(discord.ui.LayoutView):
    """The card the invited person receives."""

    def __init__(self, studio: str, url: str, game: Optional[str], sender_id: int):
        super().__init__()
        lines = [f"**{discord.utils.escape_markdown(studio)}** wants a group chat with you."]
        if game:
            lines.append(f"**Game:** {discord.utils.escape_markdown(game)}")
        lines.append(f"**Sent by:** <@{sender_id}>")
        self.add_item(discord.ui.Container(
            discord.ui.TextDisplay("## 📨 GC Invite"),
            discord.ui.TextDisplay("\n".join(lines)),
            discord.ui.Separator(),
            discord.ui.ActionRow(discord.ui.Button(style=discord.ButtonStyle.link, label="Join Group Chat", url=url)),
            accent_colour=discord.Colour.blurple(),
        ))


@app_commands.command(name="gc-invite", description="DM someone a group chat invite for a studio (Executives only)")
@app_commands.describe(
    user="Who receives the invite", studio="The studio that wants the GC", invite="The group chat invite link",
    game="(Optional) The claimed game it is about",
)
@app_commands.guild_only()
@app_commands.checks.cooldown(1, 5.0)
@executives_only()
async def gc_invite_command(
    interaction: discord.Interaction, user: discord.User, studio: app_commands.Range[str, 1, 60],
    invite: app_commands.Range[str, 1, 200], game: Optional[str] = None,
):
    await interaction.response.defer(ephemeral=True)

    async def reply(text: str):
        await interaction.followup.send(text, ephemeral=True, allowed_mentions=NO_MENTIONS)

    if user.bot:
        return await reply("Bots can't receive invites.")
    if (url := invite_url(invite)) is None:
        return await reply("That isn't a Discord invite link. It should look like `https://discord.gg/abc123`.")
    if not (studio := clean_studio(studio)):
        return await reply("Give me the studio's name.")
    claim = None
    if game:
        if not (game.isdecimal() and len(game) <= 18 and (claim := await db.claim(int(game)))):
            return await reply("Pick the game from the list (only claimed games), or leave it empty.")

    number = await db.add_gc_invite({
        "user_id": user.id, "user_name": user.display_name, "studio": studio, "invite_url": url,
        "game_uid": claim and claim["uid"], "game_name": claim and claim["name"],
        "sent_by": interaction.user.id, "sent_at": int(time.time()),
    })
    try:
        await user.send(view=InviteView(studio, url, claim and claim["name"], interaction.user.id), allowed_mentions=NO_MENTIONS)
    except discord.HTTPException:
        return await reply(f"⚠️ Saved as GC invite #{number}, but {user.mention} has DMs closed. Send them this link: <{url}>")
    await db.mark_gc_delivered(number)
    await reply(f"✅ GC invite #{number} for **{discord.utils.escape_markdown(studio)}** sent to {user.mention}.")


@gc_invite_command.autocomplete("studio")
async def _studios(interaction: discord.Interaction, current: str):
    return [app_commands.Choice(name=s, value=s) for s in KNOWN_STUDIOS if current.casefold() in s.casefold()][:25]


@gc_invite_command.autocomplete("game")
async def _claimed_games(interaction: discord.Interaction, current: str):
    if not is_executive(interaction.user):  # autocomplete skips the command checks
        return []
    return [app_commands.Choice(name=r["name"][:100], value=str(r["uid"])) for r in await db.find_claims(current)]


@app_commands.command(name="gc-list", description="See the group chat invites that were sent")
@app_commands.describe(user="Whose invites (Executives only; scouts always see their own)", studio="Only this studio")
@app_commands.guild_only()
@app_commands.checks.cooldown(1, 3.0)
async def gc_list_command(
    interaction: discord.Interaction, user: Optional[discord.User] = None, studio: Optional[str] = None,
):
    await interaction.response.defer(ephemeral=True)
    if is_executive(interaction.user):
        user_id = user.id if user else None
    else:
        user_id = interaction.user.id
    rows, total = await db.gc_invites(user_id, clean_studio(studio or "") or None)
    if not rows:
        return await interaction.followup.send("No GC invites found.", ephemeral=True)

    lines = []
    for r in rows:
        game = f" · {discord.utils.escape_markdown(r['game_name'])}" if r["game_name"] else ""
        sent = "" if r["delivered"] else " · ⚠️ DM failed"
        lines.append(
            f"**#{r['id']}** · {discord.utils.escape_markdown(r['studio'])}{game}\n"
            f"<@{r['user_id']}> · <t:{r['sent_at']}:R> · [invite]({r['invite_url']}){sent}"
        )
    embed = discord.Embed(title="📨 GC invites", description="\n".join(lines)[:4000], colour=discord.Colour.blurple())
    embed.set_footer(text=f"Showing {len(rows)} of {total}")
    await interaction.followup.send(embed=embed, ephemeral=True)


def register(bot):
    for command in (gc_invite_command, gc_list_command):
        bot.tree.add_command(command)
