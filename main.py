import asyncio
import os
import time
import traceback

import discord
from discord import app_commands
from discord.ext import commands

import claims
import search
from feed import format_report, run_cycle, start_feed
from submissions import admin_only, register_submission_commands
from utils import (
    MAX_LOG_IMAGES,
    GameStatsError,
    build_game_log,
    check_cookie,
    close_session,
    fetch_game_data,
    get_game_stats,
    is_image,
    load_emojis,
)

PER_MESSAGE_LIMIT = 10  # Discord's max attachments per message
START_TIMEOUT = 120  # seconds to wait for the first upload
IDLE_TIMEOUT = 60  # seconds to wait for a follow-up message after each upload (type "done" to finish instantly)
FINISH_WORDS = {"skip", "done"}
TOTAL_COLLECT_SECONDS = 600  # hard cap: the interaction's follow-up token dies after 15 minutes


async def _lag_watchdog():
    """Prints a line whenever the event loop was blocked: a blocked loop is what makes buttons answer
    too late ("didn't respond in time"), so this shows exactly when and for how long it happens."""
    loop = asyncio.get_running_loop()
    while True:
        start = loop.time()
        await asyncio.sleep(0.5)
        lag = loop.time() - start - 0.5
        if lag > 0.75:
            print(f"[lag] the bot was frozen for {lag:.1f}s (buttons pressed now would fail)")


class BloxBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True  # needed to read "skip" and image uploads in /log
        # Nothing the bot posts may ping anyone by default (game names can contain @everyone); sends that
        # really need a ping pass allowed_mentions themselves.
        super().__init__(
            command_prefix=commands.when_mentioned,
            intents=intents,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        self._cookie_checked = False
        self.feed_task = None
        self.claims_task = None
        self.lag_task = None

    async def setup_hook(self):
        # Sync once at startup (on_ready can fire many times and syncing there is rate limited)
        try:
            synced = await self.tree.sync()
            print(f"[startup] synced {len(synced)} commands: {', '.join(c.name for c in synced)}")
        except Exception:  # a failed sync must not stop the bot from starting
            print("[startup] command sync FAILED (the old commands stay registered):")
            traceback.print_exc()
        self.claims_task = await claims.start(self)  # before the feed, so its first cards show the right buttons
        self.feed_task = start_feed(self)
        self.lag_task = asyncio.get_running_loop().create_task(_lag_watchdog(), name="lag-watchdog")

    async def on_ready(self):
        print(f"Logged in as {self.user}")
        await load_emojis(self)  # finds :DISCORD: / :ROBLOX: by name
        if not self._cookie_checked:
            self._cookie_checked = True
            await check_cookie()  # prints if the Roblox cookie works

    async def close(self):
        tasks = [t for t in (self.feed_task, self.claims_task, self.lag_task) if t]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)  # let them finish their cleanup
        await claims.close()
        await close_session()
        await super().close()


bot = BloxBot()
register_submission_commands(bot)  # /submit-game and /remove-game
claims.register(bot)  # the Messaged button on every game card
search.register_search_command(bot)  # /search


async def collect_images(interaction: discord.Interaction) -> list:
    """Waits for the command user to upload images in the channel.

    Keeps listening after EVERY upload (a message with 9 images used to end it early, so a second
    message with the rest was lost). It stops when the user types done/skip, the idle timer runs
    out, or MAX_LOG_IMAGES is reached.
    """

    def check(m: discord.Message) -> bool:
        if m.author.id != interaction.user.id or m.channel.id != interaction.channel_id:
            return False
        return m.content.strip().lower() in FINISH_WORDS or any(is_image(a) for a in m.attachments)

    images = []
    timeout = START_TIMEOUT
    hard_deadline = time.monotonic() + TOTAL_COLLECT_SECONDS
    while len(images) < MAX_LOG_IMAGES:
        timeout = min(timeout, hard_deadline - time.monotonic())
        if timeout <= 0:
            break
        try:
            msg = await bot.wait_for("message", check=check, timeout=timeout)
        except asyncio.TimeoutError:
            break
        batch = [a for a in msg.attachments if is_image(a)]
        images.extend(batch)
        if not batch:  # they typed "skip" / "done"
            break
        timeout = IDLE_TIMEOUT  # wait for more messages; "done" ends it right away
    return images[:MAX_LOG_IMAGES]


@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.CheckFailure):  # e.g. admin-only / scouts-only commands
        text = str(error) or "You can't use this command."
        if interaction.response.is_done():
            await interaction.followup.send(text, ephemeral=True)
        else:
            await interaction.response.send_message(text, ephemeral=True)
        return
    if isinstance(error, app_commands.CommandOnCooldown):
        text = f"Slow down: try again in {error.retry_after:.0f}s."
        if interaction.response.is_done():
            await interaction.followup.send(text, ephemeral=True)
        else:
            await interaction.response.send_message(text, ephemeral=True)
        return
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
@app_commands.checks.cooldown(1, 5.0)  # per user: spamming it would get the bot rate limited by Roblox
async def stats(interaction: discord.Interaction, link: str):
    await interaction.response.defer()
    try:
        view = await get_game_stats(link)
    except GameStatsError as e:
        await interaction.followup.send(str(e), ephemeral=True)
        return
    await interaction.followup.send(view=view)


@bot.tree.command(name="feedscan", description="Run a game feed scan now (admin only)")
@app_commands.describe(post="Actually post the matches (default: just show what it found)")
@admin_only()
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
@app_commands.checks.cooldown(1, 15.0)
async def log(interaction: discord.Interaction, link: str):
    await interaction.response.defer(ephemeral=True)
    try:
        data = await fetch_game_data(link, with_links=True)
    except GameStatsError as e:
        await interaction.followup.send(str(e), ephemeral=True)
        return

    await interaction.followup.send(
        f"📸 Send your images now in this channel (up to {MAX_LOG_IMAGES}).\n"
        f"Discord allows {PER_MESSAGE_LIMIT} per message, so send any extra in more messages.\n"
        f"Type `done` when you've sent everything (or `skip` for no images). "
        f"I wait {START_TIMEOUT}s for the first upload, then {IDLE_TIMEOUT}s after each one.",
        ephemeral=True,
    )
    images = await collect_images(interaction)

    try:
        view, files = await build_game_log(data, images)
    except GameStatsError as e:
        await interaction.followup.send(str(e), ephemeral=True)
        return

    try:
        await interaction.followup.send(view=view, files=files)
    except discord.HTTPException as e:
        print(f"[log] send failed: HTTP {e.status}, code {e.code}, {e.text}")
        await interaction.followup.send(
            f"Couldn't post the log (Discord error {e.status}).\n```{(e.text or '')[:300]}```",
            ephemeral=True,
        )
        return
    await interaction.edit_original_response(content="Logged ✅")


if __name__ == "__main__":
    token = os.getenv("DISCORD_TOKEN")
    if not token:
        raise SystemExit("Set the DISCORD_TOKEN environment variable first.")
    bot.run(token)
