"""Claim system: the "Messaged" button on every game card, so two scouts never message the same owner.

Storage is a Firebase Realtime Database used through its plain REST API (no SDK, no key: the
database is public). Set the DATABASE environment variable to its URL.

    /claims/{universe id} = {"t": epoch seconds, "u": scout's Discord id, "ch": ticket channel id (optional)}

A claim is removed
  * 72 hours after "t", OR
  * when its submission ticket is closed (submissions.py calls release()).
A claim that belongs to an open ticket ("ch" is set) is NOT timed out: the game stays locked while the
ticket is open, otherwise another scout could message the owner again mid-negotiation. If such a
ticket's channel disappears without the bot seeing it (deleted by hand, bot offline), the sync finds
out and drops the claim.

Why it is cheap:
  * every claim lives in memory (_cache), so drawing a card never touches the network;
  * one GET every SYNC_SECONDS refreshes the cache, and ALL expired claims are deleted with ONE request;
  * claiming is one conditional write ("only if nothing is stored here"), so it is atomic: two scouts
    clicking at the same moment can't both win.
"""

import asyncio
import json
import os
import time
import traceback
from typing import Optional

import aiohttp
import discord

# ------------------------------------------------------------------ config

DB_URL = (os.getenv("DATABASE") or "").strip().rstrip("/")  # e.g. https://xxx-default-rtdb.firebasedatabase.app
ROOT = "claims"  # the node everything is stored under
CLAIM_TTL = 72 * 3600  # a claim without a ticket is removed this long after it was made
SYNC_SECONDS = 600  # cache refresh + cleanup interval (one small download each)
HTTP_TIMEOUT = 8  # seconds per Firebase request (a button click must answer fast)

# ------------------------------------------------------------------- state

_cache: dict = {}  # universe id (str) -> claim record, mirrors the database
_lock: Optional[asyncio.Lock] = None  # claim / release / sync never overlap, so the cache can't go stale
_bot = None
_session: Optional[aiohttp.ClientSession] = None


def enabled() -> bool:
    return bool(DB_URL)


def _get_lock() -> asyncio.Lock:
    global _lock
    if _lock is None:
        _lock = asyncio.Lock()
    return _lock


def _http() -> aiohttp.ClientSession:
    global _session
    if _session is None or _session.closed:
        _session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=HTTP_TIMEOUT), cookie_jar=aiohttp.DummyCookieJar()
        )
    return _session


async def close():
    if _session is not None and not _session.closed:
        await _session.close()


# --------------------------------------------------------------- REST layer


async def _call(method: str, path: str = "", *, body=None, headers: dict = None):
    """One Firebase request -> (status, parsed JSON or None, response headers).
    status 0 means the network failed. 412 (a conditional write lost) is normal and not logged."""
    url = f"{DB_URL}/{ROOT}/{path}.json" if path else f"{DB_URL}/{ROOT}.json"
    try:
        async with _http().request(method, url, json=body, headers=headers) as r:
            text = await r.text()
            try:
                data = json.loads(text) if text else None
            except ValueError:
                data = None
            if r.status >= 400 and r.status != 412:
                print(f"[claims] {method} /{ROOT}/{path} -> HTTP {r.status} {text[:200]}")
            return r.status, data, r.headers
    except (aiohttp.ClientError, asyncio.TimeoutError) as e:
        print(f"[claims] {method} /{ROOT}/{path} failed: {e!r}")
        return 0, None, {}


def _alive(rec, now: float) -> bool:
    """False for claims that should be gone: timed out, malformed, or tied to a ticket that no longer exists."""
    if not isinstance(rec, dict):
        return False
    channel_id = rec.get("ch")
    if channel_id:
        if _bot is None or not _bot.is_ready():  # can't tell yet: keep it
            return True
        return _bot.get_channel(channel_id) is not None
    t = rec.get("t")
    return isinstance(t, (int, float)) and now - t < CLAIM_TTL


# --------------------------------------------------------------- public API


def get(uid) -> Optional[dict]:
    """The live claim on a game, or None. Memory only, so it is safe to call while drawing cards."""
    rec = _cache.get(str(uid))
    return rec if rec is not None and _alive(rec, time.time()) else None


def is_claimed(uid) -> bool:
    return get(uid) is not None


async def claim(uid, user_id: int):
    """Marks a game as messaged. Returns (status, record):
        ("ok", new record)       saved, the game is yours
        ("taken", live record)   somebody claimed it first
        ("error", None)          database unreachable / rules refuse: nothing was saved"""
    uid = str(uid)
    rec = {"t": int(time.time()), "u": user_id}
    async with _get_lock():
        etag = "null_etag"  # Firebase's way of saying "only write if nothing is stored here"
        for _ in range(3):
            status, _data, _h = await _call("PUT", uid, body=rec, headers={"if-match": etag})
            if status == 200:
                _cache[uid] = rec
                return "ok", rec
            if status != 412:
                return "error", None
            # Something is stored. Is it still a live claim, or a leftover waiting for the cleanup?
            status, current, headers = await _call("GET", uid, headers={"X-Firebase-ETag": "true"})
            if status != 200:
                return "error", None
            if current is not None and _alive(current, time.time()):
                _cache[uid] = current
                return "taken", current
            # leftover: overwrite it, but only if nobody changed it since we read it
            etag = headers.get("ETag") if current is not None else "null_etag"
            if not etag:
                return "error", None
    return "error", None


async def claim_for_ticket(uid, user_id: int, channel_id: int) -> bool:
    """A submitted game is always claimed, whatever it was before. Lives until its ticket closes."""
    uid = str(uid)
    rec = {"t": int(time.time()), "u": user_id, "ch": channel_id}
    async with _get_lock():
        status, _data, _h = await _call("PUT", uid, body=rec)
        if status == 200:
            _cache[uid] = rec
            return True
    return False


async def release(uid) -> bool:
    """Removes a claim (ticket closed, game removed). Not being there counts as success."""
    uid = str(uid)
    async with _get_lock():
        status, _data, _h = await _call("DELETE", uid)
        if status == 200:
            _cache.pop(uid, None)
            return True
    return False


async def sync() -> bool:
    """Reloads the cache from the database and deletes every dead claim with one request."""
    async with _get_lock():
        status, data, _h = await _call("GET")
        if status != 200:
            return False
        data = data if isinstance(data, dict) else {}
        now = time.time()
        dead = [k for k, v in data.items() if not _alive(v, now)]
        if dead:
            status, _d, _h = await _call("PATCH", body={k: None for k in dead})  # null = delete, all in one go
            if status == 200:
                print(f"[claims] removed {len(dead)} expired claim(s)")
        gone = set(dead)
        _cache.clear()
        _cache.update({k: v for k, v in data.items() if k not in gone})
    return True


async def _sync_loop(bot):
    await bot.wait_until_ready()  # claims tied to tickets can only be checked once channels are known
    while True:
        try:
            await sync()
        except asyncio.CancelledError:
            raise
        except Exception:
            traceback.print_exc()
        await asyncio.sleep(SYNC_SECONDS)


async def start(bot) -> Optional[asyncio.Task]:
    """Loads the claims, then keeps them fresh. Await it in setup_hook, before the feed starts, so the
    first cards already show the right button state. Keep the task (main.py cancels it on shutdown)."""
    global _bot
    _bot = bot
    if not enabled():
        print("[claims] DATABASE is not set: the Messaged button is turned off")
        return None
    ok = await sync()
    print(f"[claims] loaded {len(_cache)} claim(s)" if ok else "[claims] couldn't reach the database yet (will retry)")
    return asyncio.get_running_loop().create_task(_sync_loop(bot), name="claims-sync")


# --------------------------------------------------------------- the button


def _can_claim(user) -> bool:
    """Scouts (and the admin), the same people who can use /submit-game."""
    from submissions import SCOUT_ROLE_ID, is_admin  # imported here: submissions -> utils -> this module

    if not SCOUT_ROLE_ID or is_admin(user.id):
        return True
    return isinstance(user, discord.Member) and user.get_role(SCOUT_ROLE_ID) is not None


async def _grey_out(interaction: discord.Interaction, custom_id: str):
    """Disables the Messaged button on the card that was clicked. Cosmetic: if Discord refuses the
    edit, the claim is still saved and any later click just answers 'already messaged'."""
    try:
        view = discord.ui.LayoutView.from_message(interaction.message)
        for item in view.walk_children():
            if getattr(item, "custom_id", None) == custom_id:
                item.disabled = True
        view.stop()  # nothing in it needs callbacks: the button is handled by MessagedButton
        await interaction.edit_original_response(view=view)
    except Exception as e:
        print(f"[claims] couldn't update the card: {e!r}")


class MessagedButton(discord.ui.DynamicItem[discord.ui.Button], template=r"claim:(?P<uid>\d+)"):
    """Survives bot restarts: Discord only sends us the custom_id, which carries the universe ID."""

    def __init__(self, uid, disabled: bool = False):
        super().__init__(
            discord.ui.Button(
                style=discord.ButtonStyle.primary,
                label="Messaged",
                emoji="📨",
                custom_id=f"claim:{uid}",
                disabled=disabled,
            )
        )
        self.uid = str(uid)

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match):
        return cls(match["uid"])

    async def callback(self, interaction: discord.Interaction):
        if not _can_claim(interaction.user):
            return await interaction.response.send_message("Only scouts can mark games as messaged.", ephemeral=True)
        await interaction.response.defer()  # the database call must not run into Discord's 3 second limit

        status, rec = await claim(self.uid, interaction.user.id)
        if status == "error":
            return await interaction.followup.send(
                "⚠️ Couldn't reach the claim database, nothing was saved. Try again in a moment.", ephemeral=True
            )

        await _grey_out(interaction, self.item.custom_id)
        if status == "ok":
            text = f"✅ Marked as messaged. This game is locked for {CLAIM_TTL // 3600}h, or until its ticket closes."
        else:
            where = f" Ticket: <#{rec['ch']}>." if rec.get("ch") else ""
            text = f"⚠️ Already messaged by <@{rec.get('u')}> <t:{int(rec.get('t', 0))}:R>.{where}"
        await interaction.followup.send(text, ephemeral=True)


    async def on_error(self, interaction: discord.Interaction, error: Exception):
        print(f"[claims] Messaged button crashed: {error!r}")
        traceback.print_exception(type(error), error, error.__traceback__)
        try:
            if interaction.response.is_done():
                await interaction.followup.send("Something went wrong. Try again.", ephemeral=True)
            else:
                await interaction.response.send_message("Something went wrong. Try again.", ephemeral=True)
        except discord.HTTPException:
            pass


def register(bot):
    bot.add_dynamic_items(MessagedButton)  # keeps the buttons working after a restart
