import os
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from utils import get_game_stats, build_game_log, GameStatsError

intents = discord.Intents.default()
bot = commands.Bot(command_prefix=commands.when_mentioned, intents=intents)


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


@bot.tree.command(name="log", description="Log a Roblox game's stats with up to 15 images")
@app_commands.describe(link="The Roblox game link")
async def log(
    interaction: discord.Interaction,
    link: str,
    image1: Optional[discord.Attachment] = None,
    image2: Optional[discord.Attachment] = None,
    image3: Optional[discord.Attachment] = None,
    image4: Optional[discord.Attachment] = None,
    image5: Optional[discord.Attachment] = None,
    image6: Optional[discord.Attachment] = None,
    image7: Optional[discord.Attachment] = None,
    image8: Optional[discord.Attachment] = None,
    image9: Optional[discord.Attachment] = None,
    image10: Optional[discord.Attachment] = None,
    image11: Optional[discord.Attachment] = None,
    image12: Optional[discord.Attachment] = None,
    image13: Optional[discord.Attachment] = None,
    image14: Optional[discord.Attachment] = None,
    image15: Optional[discord.Attachment] = None,
):
    await interaction.response.defer()
    images = [
        a
        for a in (
            image1, image2, image3, image4, image5, image6, image7, image8,
            image9, image10, image11, image12, image13, image14, image15,
        )
        if a is not None
    ]
    try:
        view, files = await build_game_log(link, images)
    except GameStatsError as e:
        await interaction.followup.send(str(e), ephemeral=True)
        return
    await interaction.followup.send(view=view, files=files)


bot.run(os.getenv("DISCORD_TOKEN"))
