import asyncio
import os
import time
import traceback

import discord
from discord import app_commands
from discord.ext import commands

from Analytics import register as register_analytics
from feed import format_report, run_cycle, start_feed
from utils import (
    MAX_LOG_IMAGES,
    GameStatsError,
    build_game_log,
    fetch_game_data,
    get_game_stats,
    is_image,
    check_cookie,
    load_emojis,
)

intents = discord.Intents.default()
intents.message_content = True  # needed to read image attachments you upload
bot = commands.Bot(command_prefix=commands.when_mentioned, intents=intents)
register_analytics(bot)  # /analytics and /analyticstest (see analytics.py)

PER_MESSAGE_LIMIT = 10  # Discord's max attachments per message
START_TIMEOUT = 60      # seconds to wait for the first upload
IDLE_TIMEOUT = 30       # seconds to wait for a follow-up message after a full one


async def collect_images(interaction: discord.Interaction) -> list:
    """Waits for the command user to upload images in the channel."""

    def check(m: discord.Message) -> bool:
        if m.author.id != interaction.user.id or m.channel.id != interaction.channel_id:
            return False
        return m.content.strip().lower() == "skip" or any(is_image(a) for a in m.attachments)

    images = []
    timeout = START_TIMEOUT
    while len(images) < MAX_LOG_IMAGES:
        try:
            msg = await bot.wait_for("message", check=check, timeout=timeout)
        except asyncio.TimeoutError:
            break
        batch = [a for a in msg.attachments if is_image(a)]
        if not batch:  # they typed "skip"
            break
        images.extend(batch)
        if len(msg.attachments) < PER_MESSAGE_LIMIT:
            break  # not a full message, so they're done uploading
        timeout = IDLE_TIMEOUT
    return images[:MAX_LOG_IMAGES]


@bot.event
async def setup_hook():
    # Sync once at startup (on_ready can fire many times and syncing there is rate limited)
    await bot.tree.sync()
    start_feed(bot)  # begins the auto game feed (see feed.py)


@bot.event
async def on_ready():
    print(f"Logged in as {bot.user}")
    await load_emojis(bot)  # finds :DISCORD: / :ROBLOX: by name
    await check_cookie()  # prints if the Roblox cookie works


@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    # Show errors in the console AND to the user instead of silently hanging
    print("".join(traceback.format_exception(type(error), error, error.__traceback__)))
    msg = "Something went wrong. Check the bot console for details."
    try:
        if interaction.response.is_done():
            await interaction.followup.send(msg, ephemeral=True)
        else:
            await interaction.response.send_message(msg, ephemeral=True)
    except discord.HTTPException:
        pass


@bot.tree.command(name="ping", description="Check if the bot is alive")
async def ping(interaction: discord.Interaction):
    await interaction.response.send_message("Pong!")


@bot.tree.command(name="stats", description="Show public stats for a Roblox game")
@app_commands.describe(link="The Roblox game link")
async def stats(interaction: discord.Interaction, link: str):
    await interaction.response.defer()
    try:
        embeds, view = await get_game_stats(link)
    except GameStatsError as e:
        await interaction.followup.send(str(e), ephemeral=True)
        return
    await interaction.followup.send(embeds=embeds, view=view)


@bot.tree.command(name="feedscan", description="Run a game feed scan now (admins only)")
@app_commands.describe(post="Actually post the matches (default: just show what it found)")
@app_commands.default_permissions(administrator=True)
async def feedscan(interaction: discord.Interaction, post: bool = False):
    await interaction.response.defer(ephemeral=True)
    try:
        report = await run_cycle(bot, post=post)
    except Exception as e:
        traceback.print_exc()
        await interaction.followup.send(f"Scan failed: {e}", ephemeral=True)
        return
    await interaction.followup.send(format_report(report), ephemeral=True)


@bot.tree.command(name="log", description="Log a Roblox game's stats with images")
@app_commands.describe(link="The Roblox game link")
async def log(interaction: discord.Interaction, link: str):
    await interaction.response.defer(ephemeral=True)
    t0 = time.perf_counter()

    try:
        data = await fetch_game_data(link, with_links=True)
    except GameStatsError as e:
        await interaction.followup.send(str(e), ephemeral=True)
        return
    print(f"[log] fetched game data in {time.perf_counter() - t0:.1f}s")

    await interaction.followup.send(
        f"📸 Send your images now in this channel (up to {MAX_LOG_IMAGES}).\n"
        f"Discord allows {PER_MESSAGE_LIMIT} per message, so send any extra in a second message.\n"
        f"Type `skip` for no images. Waiting {START_TIMEOUT}s...",
        ephemeral=True,
    )
    images = await collect_images(interaction)
    print(f"[log] collected {len(images)} image(s) at {time.perf_counter() - t0:.1f}s")

    try:
        view, files = await build_game_log(data, images)
    except GameStatsError as e:
        await interaction.followup.send(str(e), ephemeral=True)
        return
    print(f"[log] downloaded images at {time.perf_counter() - t0:.1f}s")

    try:
        await interaction.followup.send(view=view, files=files)
    except discord.HTTPException as e:
        print(f"[log] send failed: HTTP {e.status}, code {e.code}, {e.text}")
        await interaction.followup.send(
            f"Couldn't post the log (Discord error {e.status}).\n```{(e.text or '')[:300]}```",
            ephemeral=True,
        )
        return
    print(f"[log] posted at {time.perf_counter() - t0:.1f}s")
    await interaction.edit_original_response(content="Logged ✅")


bot.run(os.getenv("DISCORD_TOKEN"))
