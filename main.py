import asyncio
import os

import discord
from discord import app_commands
from discord.ext import commands

from utils import (
    MAX_LOG_IMAGES,
    GameStatsError,
    build_game_log,
    fetch_game_data,
    get_game_stats,
)

intents = discord.Intents.default()
intents.message_content = True  # needed to read image attachments you upload
bot = commands.Bot(command_prefix=commands.when_mentioned, intents=intents)

PER_MESSAGE_LIMIT = 10  # Discord's max attachments per message
START_TIMEOUT = 90      # seconds to wait for the first upload
IDLE_TIMEOUT = 30       # seconds to wait for a follow-up message after a full one


def _is_image(att: discord.Attachment) -> bool:
    return (att.content_type or "").startswith("image/")


async def collect_images(interaction: discord.Interaction) -> list:
    """Waits for the command user to upload images in the channel."""

    def check(m: discord.Message) -> bool:
        if m.author.id != interaction.user.id or m.channel.id != interaction.channel_id:
            return False
        return m.content.strip().lower() == "skip" or any(_is_image(a) for a in m.attachments)

    images = []
    timeout = START_TIMEOUT
    while len(images) < MAX_LOG_IMAGES:
        try:
            msg = await bot.wait_for("message", check=check, timeout=timeout)
        except asyncio.TimeoutError:
            break
        batch = [a for a in msg.attachments if _is_image(a)]
        if not batch:  # they typed "skip"
            break
        images.extend(batch)
        if len(msg.attachments) < PER_MESSAGE_LIMIT:
            break  # not a full message, so they're done uploading
        timeout = IDLE_TIMEOUT
    return images[:MAX_LOG_IMAGES]


@bot.event
async def on_ready():
    await bot.tree.sync()
    print(f"Logged in as {bot.user}")


@bot.tree.command(name="ping", description="Check if the bot is alive")
async def ping(interaction: discord.Interaction):
    await interaction.response.send_message("Pong!")


@bot.tree.command(name="stats", description="Show public stats for a Roblox game")
@app_commands.describe(link="The Roblox game link")
async def stats(interaction: discord.Interaction, link: str):
    await interaction.response.defer()
    try:
        embed, view = await get_game_stats(link)
    except GameStatsError as e:
        await interaction.followup.send(str(e), ephemeral=True)
        return
    await interaction.followup.send(embed=embed, view=view)


@bot.tree.command(name="log", description="Log a Roblox game's stats with images")
@app_commands.describe(link="The Roblox game link")
async def log(interaction: discord.Interaction, link: str):
    await interaction.response.defer(ephemeral=True)

    try:
        data = await fetch_game_data(link)
    except GameStatsError as e:
        await interaction.followup.send(str(e), ephemeral=True)
        return

    await interaction.followup.send(
        f"📸 Send your images now in this channel (up to {MAX_LOG_IMAGES}).\n"
        f"Discord allows {PER_MESSAGE_LIMIT} per message, so send any extra in a second message.\n"
        f"Type `skip` for no images. Waiting {START_TIMEOUT}s...",
        ephemeral=True,
    )
    images = await collect_images(interaction)

    try:
        view, files = await build_game_log(data, images)
    except GameStatsError as e:
        await interaction.followup.send(str(e), ephemeral=True)
        return

    await interaction.followup.send(view=view, files=files)
    await interaction.edit_original_response(content="Logged ✅")


bot.run(os.getenv("DISCORD_TOKEN"))
