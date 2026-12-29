"""Entry point. Run with the DISCORD_TOKEN environment variable set (and optionally ROBLOX_COOKIE / DB_PATH).

    main.py      the bot, startup / shutdown, error handling, guild lock
    database.py  SQLite storage and queries
    feeds.py     settings, Roblox client, game cards, auto feed, /search /watch /remind /stats /feedscan
    graphs.py    /ccu-graph (CCU history chart with 1d / 7d growth)
    lists.py     /top and /games: ranked lists of tracked games (growth, CCU, visits, age) with paged embeds
    claims.py    claim system (game link -> card, marked DMed), /mark (Executives mark GCs), daily GC claim logs
    tickets.py   /submit-game /remove-game /transcript /log and the transcript renderer
    payments.py  /add-receipt /receipts /settle-receipt /invoice
    gc_tracker.py  /gc-invite /gc-list
"""

import asyncio
import os
import traceback

import discord
from discord import app_commands
from discord.ext import commands

import claims
import database as db
import feeds
import gc_tracker
import graphs
import lists
import payments
import tickets


async def _lag_watchdog():
    """Prints a line whenever the event loop was blocked (that is what makes buttons answer too late)."""
    loop = asyncio.get_running_loop()
    while True:
        start = loop.time()
        await asyncio.sleep(0.5)
        if (lag := loop.time() - start - 0.5) > 0.75:
            print(f"[lag] the bot was frozen for {lag:.1f}s (buttons pressed now would fail)")


EXECUTIVE_COMMANDS = {"mark", *payments.COMMANDS, *gc_tracker.COMMANDS}


class RoleLockedTree(app_commands.CommandTree):
    """Every slash command goes through this check: only inside GUILD_ID, and only for the scout role (and the admin).
    The one exception: Executives may use EXECUTIVE_COMMANDS without having the scout role."""

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.guild_id != feeds.GUILD_ID:
            raise app_commands.CheckFailure("This bot only works in its own server.")
        allowed = feeds.is_scout(interaction.user) or (
            interaction.command is not None and interaction.command.name in EXECUTIVE_COMMANDS and claims.is_executive(interaction.user)
        )
        if not allowed:
            raise app_commands.CheckFailure("Only members with the scout role can use this bot.")
        if interaction.type is discord.InteractionType.application_command:  # not autocomplete (3s limit)
            feeds.command_patience(interaction)  # wait out Roblox rate limits instead of failing
        return True


class BloxBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True  # /log reads "done" and image uploads
        # nothing the bot posts pings anyone by default (game names can contain @everyone); sends that need a ping say so
        # help_command=None: discord.py's built-in "@Bot help" must not answer
        super().__init__(command_prefix=commands.when_mentioned, intents=intents, tree_cls=RoleLockedTree, help_command=None,
                         allowed_mentions=discord.AllowedMentions.none())
        self.tasks: list = []
        self._ready_once = False

    async def on_message(self, message: discord.Message):
        """The bot has no prefix commands. Skipping commands.Bot's own handler stops it from logging a CommandNotFound traceback
        for every "@Bot top games" (the extra listeners in claims.py / tickets.py still receive every message)."""

    async def setup_hook(self):
        await db.init(never_limits=(feeds.MAX_AGE_DAYS, feeds.MAX_VISITS))
        try:  # commands live in ONE guild only; the global list is emptied so nothing shows up twice
            guild = discord.Object(feeds.GUILD_ID)
            self.tree.copy_global_to(guild=guild)
            self.tree.clear_commands(guild=None)
            await self.http.bulk_upsert_global_commands(self.application_id, [])  # delete every old global command
            synced = await self.tree.sync(guild=guild)
            left = await self.tree.fetch_commands()  # what Discord still holds globally (should be 0)
            print(f"[startup] synced {len(synced)} commands to guild {feeds.GUILD_ID}: {', '.join(c.name for c in synced)}")
            print(f"[startup] global commands left on Discord: {len(left)}")
        except Exception:  # a failed sync must not stop the bot from starting
            print("[startup] command sync FAILED (the old commands stay registered):")
            traceback.print_exc()
        loop = asyncio.get_running_loop()
        self.tasks = [loop.create_task(db.maintenance_loop(), name="db-maintenance"),
                      loop.create_task(_lag_watchdog(), name="lag-watchdog"), *feeds.start(self), *claims.start(self)]

    async def on_ready(self):
        print(f"Logged in as {self.user}")
        await feeds.load_emojis(self)
        if not self._ready_once:  # on_ready can fire many times
            self._ready_once = True
            await feeds.check_cookie()
            await tickets.reconcile(self)

    async def close(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)  # let them finish their cleanup
        await feeds.close_session()
        await db.close()  # saves anything not yet written
        await super().close()


bot = BloxBot()
feeds.register(bot)
tickets.register(bot)
graphs.register(bot)
lists.register(bot)
claims.register(bot)
payments.register(bot)
gc_tracker.register(bot)


@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.CheckFailure):
        text = str(error) or "You can't use this command."
    elif isinstance(error, app_commands.CommandOnCooldown):
        text = f"Slow down: try again in {error.retry_after:.0f}s."
    elif isinstance(error, app_commands.CommandInvokeError) and isinstance(error.original, feeds.GameStatsError):
        text = str(error.original)  # e.g. a Roblox lookup that failed: say why instead of "something went wrong"
    else:  # show errors in the console AND to the user instead of silently hanging
        print("".join(traceback.format_exception(type(error), error, error.__traceback__)))
        text = "Something went wrong. Check the bot console for details."
    try:
        send = interaction.followup.send if interaction.response.is_done() else interaction.response.send_message
        await send(text, ephemeral=True)
    except discord.HTTPException:
        pass


if __name__ == "__main__":
    if not (token := os.getenv("DISCORD_TOKEN")):
        raise SystemExit("Set the DISCORD_TOKEN environment variable first.")
    bot.run(token)
