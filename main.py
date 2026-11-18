import os

import discord
from discord import app_commands
from discord.ext import commands

from utils import get_game_stats, GameStatsError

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


bot.run(os.getenv("DISCORD_TOKEN"))
