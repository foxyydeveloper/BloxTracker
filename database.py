"""All storage for the bot: one SQLite file (standard library, no server, no extra install).

Replaces Firebase and the old JSON files. Hot lookups (claims, Discord checks, posted games) are
mirrored in memory and written through, so drawing a card or running a scan never waits on the disk.

    claims         "Messaged" locks and ticket locks
    submissions    scouted games and their tickets
    discord_cache  games checked for a Discord link
    never          games too old / too visited for every feed
    posted         games already posted in each feed channel
    games          compact pool of recently seen games, filtered with SQL by /search
    watches, samples, alarms    /watch CCU history and /alarm
    reminders      /remind

Nothing in here imports discord or roblox code, so every other module can import it freely.
To move to MySQL/Postgres later, only this file has to change.
"""

import asyncio
import json
import os
import sqlite3
import threading
import time
import traceback
from typing import Optional

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.getenv("DB_PATH") or os.path.join(BASE_DIR, "bot.db")

# ------------------------------------------------------------------ retention
CLAIM_TTL = 72 * 3600  # a "Messaged" claim without a ticket expires after this
DISCORD_HAS_TTL = 24 * 3600  # a Discord link found for a game is reused this long
DISCORD_NONE_TTL = 6 * 3600  # a game found without Discord is not re-checked this long
POOL_KEEP = 24 * 3600  # /search pool: games not seen for this long are dropped
POSTED_KEEP = 90 * 86400  # posted-game memory per channel
SAMPLE_KEEP = 14 * 86400  # /watch CCU samples
NEVER_MAX = 300_000  # permanently rejected game ids kept
STALE_SUBMISSION = 300  # a submission that never got a ticket (crash) stops blocking after this
MAINTENANCE_SECONDS = 600
POOL_CCU_SLACK = (0.6, 1.5)  # pool CCU may be minutes old: look at a wider CCU band, then re-check live

SCHEMA = """
CREATE TABLE IF NOT EXISTS claims (
    uid INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, at INTEGER NOT NULL, channel_id INTEGER);
CREATE TABLE IF NOT EXISTS submissions (
    uid INTEGER PRIMARY KEY, name TEXT NOT NULL, place_id INTEGER NOT NULL, owner_id INTEGER, owner_name TEXT,
    owner_discord_id INTEGER NOT NULL, deal TEXT NOT NULL, scout_id INTEGER NOT NULL, submitted_at INTEGER NOT NULL,
    channel_id INTEGER, closed_at INTEGER, closed_by INTEGER);
CREATE INDEX IF NOT EXISTS submissions_channel ON submissions(channel_id);
CREATE TABLE IF NOT EXISTS discord_cache (uid INTEGER PRIMARY KEY, found_at INTEGER NOT NULL, links TEXT);
CREATE TABLE IF NOT EXISTS never (uid INTEGER PRIMARY KEY, at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS posted (
    channel_id INTEGER NOT NULL, uid INTEGER NOT NULL, at INTEGER NOT NULL, PRIMARY KEY (channel_id, uid)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS games (
    uid INTEGER PRIMARY KEY, name TEXT NOT NULL, ccu INTEGER NOT NULL, visits INTEGER NOT NULL,
    created INTEGER NOT NULL, seen INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS games_ccu ON games(ccu);
CREATE TABLE IF NOT EXISTS watches (
    uid INTEGER PRIMARY KEY, name TEXT NOT NULL, place_id INTEGER NOT NULL, added_by INTEGER NOT NULL,
    added_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS samples (
    uid INTEGER NOT NULL, ts INTEGER NOT NULL, ccu INTEGER NOT NULL, PRIMARY KEY (uid, ts)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS alarms (
    id INTEGER PRIMARY KEY AUTOINCREMENT, uid INTEGER NOT NULL, user_id INTEGER NOT NULL,
    channel_id INTEGER NOT NULL, above INTEGER NOT NULL, threshold INTEGER NOT NULL, at INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS alarms_uid ON alarms(uid);
CREATE TABLE IF NOT EXISTS reminders (
    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, channel_id INTEGER NOT NULL,
    due INTEGER NOT NULL, message TEXT NOT NULL, at INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS reminders_due ON reminders(due);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""

# ------------------------------------------------------------------ connection

_conn: Optional[sqlite3.Connection] = None
_lock = threading.Lock()  # one statement at a time; every call runs in a worker thread, never on the event loop


def _in_txn(fn):
    with _lock:
        try:
            result = fn(_conn)
            _conn.commit()
            return result
        except BaseException:
            _conn.rollback()
            raise


async def transact(fn):
    """Runs fn(connection) in a thread as ONE transaction (all or nothing)."""
    return await asyncio.to_thread(_in_txn, fn)


async def query(sql: str, args=()) -> list:
    return await transact(lambda c: [dict(r) for r in c.execute(sql, args)])


async def execute(sql: str, args=()) -> int:
    """Returns the number of rows changed."""
    return await transact(lambda c: c.execute(sql, args).rowcount)


async def execute_many(sql: str, rows) -> None:
    rows = list(rows)
    if rows:
        await transact(lambda c: c.executemany(sql, rows))


# ------------------------------------------------------------------ memory mirrors

_claims: dict = {}  # uid -> {"u": user id, "t": epoch, "ch": ticket channel id or None}
_has: dict = {}  # uid -> (epoch, links)   games found WITH a Discord link
_none: dict = {}  # uid -> epoch           games found without one
_never: set = set()
_posted: dict = {}  # channel id -> set of uids
_dirty_discord: set = set()
_never_new: list = []
_posted_new: list = []
_claims_lock: Optional[asyncio.Lock] = None


def _alock() -> asyncio.Lock:
    global _claims_lock
    if _claims_lock is None:
        _claims_lock = asyncio.Lock()
    return _claims_lock


def _connect():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(SCHEMA)
    conn.commit()
    return conn


async def init(never_limits: tuple = (float("inf"), float("inf"))):
    """Opens the database and loads the hot data into memory. never_limits = (max age days, max visits)
    of the feeds: the 'never' list is only trusted if those limits did not get wider since it was saved."""
    global _conn
    _conn = await asyncio.to_thread(_connect)
    await transact(_import_legacy)
    now = time.time()

    for r in await query("SELECT uid, user_id, at, channel_id FROM claims"):
        _claims[r["uid"]] = {"u": r["user_id"], "t": r["at"], "ch": r["channel_id"]}
    for r in await query("SELECT uid, found_at, links FROM discord_cache"):
        if r["links"] is None:
            if now - r["found_at"] < DISCORD_NONE_TTL:
                _none[r["uid"]] = r["found_at"]
        elif now - r["found_at"] < DISCORD_HAS_TTL:
            _has[r["uid"]] = (r["found_at"], json.loads(r["links"]))
    for r in await query("SELECT channel_id, uid FROM posted"):
        _posted.setdefault(r["channel_id"], set()).add(r["uid"])

    saved = {r["key"]: r["value"] for r in await query("SELECT key, value FROM meta")}
    max_age, max_visits = (float(x) for x in never_limits)
    if max_age <= float(saved.get("never_age", "-1")) and max_visits <= float(saved.get("never_visits", "-1")):
        rows = await query("SELECT uid FROM never ORDER BY at DESC LIMIT ?", (NEVER_MAX,))
        _never.update(r["uid"] for r in rows)
    else:  # limits got wider (or first run): old rejects may be wrong now
        await execute("DELETE FROM never")
    await execute_many(
        "INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)",
        [("never_age", repr(max_age)), ("never_visits", repr(max_visits))],
    )
    print(
        f"[db] {DB_PATH}: {len(_claims)} claims, {len(_has)}+{len(_none)} Discord checks, "
        f"{len(_never)} rejected games, {sum(map(len, _posted.values()))} posted games"
    )


def _import_legacy(conn):
    """One-time import of the old JSON files (submitted_games.json, posted_games.json), then they are renamed."""
    now = int(time.time())
    path = os.path.join(BASE_DIR, "submitted_games.json")
    if os.path.exists(path):
        try:
            with open(path) as f:
                old = json.load(f)
            rows = [
                (int(uid), r["name"], int(r["place_id"]), r.get("owner_id"), r.get("owner_name"),
                 int(r["owner_discord_id"]), r["deal"], int(r["scout_id"]), int(r["submitted_at"]),
                 r.get("channel_id"), r.get("closed_at"), r.get("closed_by"))
                for uid, r in old.items()
            ]
            conn.executemany("INSERT OR IGNORE INTO submissions VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", rows)
            os.replace(path, path + ".imported")
            print(f"[db] imported {len(rows)} submissions from submitted_games.json")
        except Exception as e:
            print(f"[db] couldn't import submitted_games.json: {e!r}")
    path = os.path.join(BASE_DIR, "posted_games.json")
    if os.path.exists(path):
        try:
            with open(path) as f:
                old = json.load(f)
            rows = [(int(ch), int(u), now) for ch, uids in old.items() for u in uids]
            conn.executemany("INSERT OR IGNORE INTO posted VALUES (?,?,?)", rows)
            os.replace(path, path + ".imported")
            print(f"[db] imported {len(rows)} posted games from posted_games.json")
        except Exception as e:
            print(f"[db] couldn't import posted_games.json: {e!r}")


async def close():
    await flush()
    if _conn is not None:
        await asyncio.to_thread(_conn.close)


# ------------------------------------------------------------------ claims ("Messaged" + tickets)


def claim_info(uid) -> Optional[dict]:
    """The live claim on a game or None. Memory only, so it is safe while drawing cards."""
    rec = _claims.get(int(uid))
    if rec and (rec["ch"] or time.time() - rec["t"] < CLAIM_TTL):  # ticket claims last until the ticket closes
        return rec
    return None


def is_claimed(uid) -> bool:
    return claim_info(uid) is not None


async def claim(uid, user_id: int):
    """Marks a game as messaged: ("ok", rec) / ("taken", rec of the winner) / ("error", None)."""
    uid = int(uid)
    async with _alock():
        rec = claim_info(uid)
        if rec:
            return "taken", rec
        rec = {"u": user_id, "t": int(time.time()), "ch": None}
        try:
            await execute("INSERT OR REPLACE INTO claims VALUES (?, ?, ?, NULL)", (uid, user_id, rec["t"]))
        except sqlite3.Error as e:
            print(f"[db] claim failed: {e!r}")
            return "error", None
        _claims[uid] = rec
        return "ok", rec


async def claim_for_ticket(uid, user_id: int, channel_id: int):
    uid, rec = int(uid), {"u": user_id, "t": int(time.time()), "ch": channel_id}
    async with _alock():
        await execute("INSERT OR REPLACE INTO claims VALUES (?, ?, ?, ?)", (uid, user_id, rec["t"], channel_id))
        _claims[uid] = rec


# ------------------------------------------------------------------ submissions

_SUB_COLS = ("uid", "name", "place_id", "owner_id", "owner_name", "owner_discord_id", "deal", "scout_id", "submitted_at")


async def _one(sql: str, args) -> Optional[dict]:
    rows = await query(sql, args)
    return rows[0] if rows else None


async def submission(uid) -> Optional[dict]:
    return await _one("SELECT * FROM submissions WHERE uid = ?", (int(uid),))


async def submission_by_channel(channel_id: int) -> Optional[dict]:
    return await _one("SELECT * FROM submissions WHERE channel_id = ?", (channel_id,))


async def submission_by_place(place_id: int) -> Optional[dict]:
    return await _one("SELECT * FROM submissions WHERE place_id = ?", (int(place_id),))


async def find_submissions(text: str, limit: int = 25) -> list:
    text = text.lower().strip()
    return await query(
        "SELECT uid, name FROM submissions WHERE ? = '' OR instr(lower(name), ?) > 0 OR instr(CAST(uid AS TEXT), ?) > 0 "
        "ORDER BY submitted_at DESC LIMIT ?",
        (text, text, text, limit),
    )


async def open_tickets() -> list:
    return await query("SELECT uid, channel_id FROM submissions WHERE channel_id IS NOT NULL AND closed_at IS NULL")


async def begin_submission(rec: dict) -> Optional[dict]:
    """Saves a new submission unless the game is already open. None = saved, else the record that blocks it.
    One statement, so two scouts submitting at the same moment can't both get through."""
    sets = ", ".join(f"{c} = excluded.{c}" for c in _SUB_COLS[1:])
    sql = (
        f"INSERT INTO submissions ({', '.join(_SUB_COLS)}) VALUES ({', '.join('?' * len(_SUB_COLS))}) "
        f"ON CONFLICT(uid) DO UPDATE SET {sets}, channel_id = NULL, closed_at = NULL, closed_by = NULL "
        "WHERE submissions.closed_at IS NOT NULL OR (submissions.channel_id IS NULL AND submissions.submitted_at < ?)"
    )
    changed = await execute(sql, [rec[c] for c in _SUB_COLS] + [int(time.time()) - STALE_SUBMISSION])
    return None if changed else await submission(rec["uid"])


async def abort_submission(uid):
    """The ticket couldn't be opened: forget the submission."""
    await execute("DELETE FROM submissions WHERE uid = ? AND channel_id IS NULL AND closed_at IS NULL", (int(uid),))


async def attach_ticket(uid, channel_id: int, user_id: int):
    """The ticket exists: remember its channel and lock the game until the ticket closes."""
    await execute("UPDATE submissions SET channel_id = ? WHERE uid = ?", (channel_id, int(uid)))
    await claim_for_ticket(uid, user_id, channel_id)


async def close_submission(uid, closed_by: int):
    """Ticket closed: the game can be messaged and submitted again."""
    uid = int(uid)
    await transact(lambda c: (
        c.execute("UPDATE submissions SET closed_at = ?, closed_by = ?, channel_id = NULL WHERE uid = ?",
                  (int(time.time()), closed_by, uid)),
        c.execute("DELETE FROM claims WHERE uid = ?", (uid,)),
    ))
    _claims.pop(uid, None)


async def delete_submission(uid) -> bool:
    uid = int(uid)
    removed = await transact(lambda c: (
        c.execute("DELETE FROM claims WHERE uid = ?", (uid,)),
        c.execute("DELETE FROM submissions WHERE uid = ?", (uid,)).rowcount,
    )[1])
    _claims.pop(uid, None)
    return bool(removed)


# ------------------------------------------------------------------ Discord link cache (memory + flush)


def discord_hit(uid) -> Optional[dict]:
    """Links of a game known to have Discord (within the TTL), else None."""
    entry = _has.get(uid)
    return entry[1] if entry and time.time() - entry[0] < DISCORD_HAS_TTL else None


def discord_none(uid) -> bool:
    t = _none.get(uid)
    return bool(t) and time.time() - t < DISCORD_NONE_TTL


def remember_discord(uid, links: dict):
    _has[uid] = (time.time(), links)
    _none.pop(uid, None)
    _dirty_discord.add(uid)


def remember_none(uid):
    _none[uid] = time.time()
    _has.pop(uid, None)
    _dirty_discord.add(uid)


# ------------------------------------------------------------------ rejected ("never") and posted games


def is_never(uid) -> bool:
    return uid in _never


def add_never(uids):
    new = [u for u in uids if u not in _never]
    _never.update(new)
    _never_new.extend(new)


def posted_ids(channel_id: int) -> set:
    return _posted.setdefault(channel_id, set())


def mark_posted(channel_id: int, uid: int):
    posted_ids(channel_id).add(uid)
    _posted_new.append((channel_id, uid))


async def flush():
    """Writes everything that changed in memory since the last flush (one transaction per table)."""
    now = int(time.time())
    ids = list(_dirty_discord)
    _dirty_discord.clear()
    new_never, new_posted = _never_new[:], _posted_new[:]
    _never_new.clear()
    _posted_new.clear()
    discord_rows = []
    for uid in ids:
        if uid in _has:
            discord_rows.append((uid, int(_has[uid][0]), json.dumps(_has[uid][1])))
        elif uid in _none:
            discord_rows.append((uid, int(_none[uid]), None))
    try:
        await execute_many("INSERT OR REPLACE INTO discord_cache VALUES (?, ?, ?)", discord_rows)
        await execute_many("INSERT OR IGNORE INTO never VALUES (?, ?)", [(u, now) for u in new_never])
        await execute_many("INSERT OR IGNORE INTO posted VALUES (?, ?, ?)", [(c, u, now) for c, u in new_posted])
    except sqlite3.Error as e:  # put it all back, the next flush retries
        print(f"[db] flush failed: {e!r}")
        _dirty_discord.update(ids)
        _never_new.extend(new_never)
        _posted_new.extend(new_posted)


# ------------------------------------------------------------------ recent-game pool (for /search)


async def save_games(rows):
    """rows: (uid, name casefolded, ccu, visits, created epoch, seen epoch)."""
    await execute_many(
        "INSERT INTO games VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(uid) DO UPDATE SET "
        "name = excluded.name, ccu = excluded.ccu, visits = excluded.visits, created = excluded.created, seen = excluded.seen",
        rows,
    )


async def search_pool(ccu: tuple, visits: tuple, days: Optional[tuple], keywords: tuple, limit: int) -> list:
    """Universe ids of recently seen games that COULD fit (CCU band widened, visits only upper-bounded because
    they only grow), closest to the middle of the CCU range first. Games known to have no Discord are left out."""
    now = time.time()
    mid = (ccu[0] + ccu[1]) / 2
    where = [
        "seen >= ?", "ccu BETWEEN ? AND ?", "visits <= ?",
        "uid NOT IN (SELECT uid FROM discord_cache WHERE links IS NULL AND found_at >= ?)",
    ]
    args = [now - POOL_KEEP, int(ccu[0] * POOL_CCU_SLACK[0]), int(ccu[1] * POOL_CCU_SLACK[1]) + 1, visits[1],
            now - DISCORD_NONE_TTL]
    if days is not None:
        where.append("created BETWEEN ? AND ?")
        args += [now - days[1] * 86400, now - days[0] * 86400]
    if keywords:
        where.append("(" + " OR ".join("instr(name, ?) > 0" for _ in keywords) + ")")
        args += list(keywords)
    rows = await query(
        f"SELECT uid FROM games WHERE {' AND '.join(where)} ORDER BY ABS(ccu - ?) LIMIT ?", args + [mid, limit]
    )
    return [r["uid"] for r in rows]


# ------------------------------------------------------------------ /watch and /alarm


async def add_watch(uid, name: str, place_id, user_id: int) -> bool:
    """True if the game is new on the watch list."""
    return bool(await execute(
        "INSERT OR IGNORE INTO watches VALUES (?, ?, ?, ?, ?)", (int(uid), name, int(place_id), user_id, int(time.time()))
    ))


async def remove_watch(uid) -> bool:
    """Stops watching and deletes the game's samples and alarms."""
    uid = int(uid)
    return bool(await transact(lambda c: (
        c.execute("DELETE FROM samples WHERE uid = ?", (uid,)),
        c.execute("DELETE FROM alarms WHERE uid = ?", (uid,)),
        c.execute("DELETE FROM watches WHERE uid = ?", (uid,)).rowcount,
    )[2]))


async def watches() -> list:
    return await query("SELECT * FROM watches ORDER BY added_at")


async def find_watches(text: str, limit: int = 25) -> list:
    text = text.lower().strip()
    return await query(
        "SELECT uid, name FROM watches WHERE ? = '' OR instr(lower(name), ?) > 0 ORDER BY name LIMIT ?", (text, text, limit)
    )


async def add_samples(rows):
    """rows: (uid, epoch, ccu)."""
    await execute_many("INSERT OR REPLACE INTO samples VALUES (?, ?, ?)", rows)


async def samples_since(since: int) -> dict:
    """uid -> [(epoch, ccu)] oldest first, for every watched game."""
    out: dict = {}
    for r in await query("SELECT uid, ts, ccu FROM samples WHERE ts >= ? ORDER BY uid, ts", (since,)):
        out.setdefault(r["uid"], []).append((r["ts"], r["ccu"]))
    return out


async def add_alarm(uid, user_id: int, channel_id: int, above: bool, threshold: int) -> int:
    return await transact(lambda c: c.execute(
        "INSERT INTO alarms (uid, user_id, channel_id, above, threshold, at) VALUES (?, ?, ?, ?, ?, ?)",
        (int(uid), user_id, channel_id, int(above), threshold, int(time.time())),
    ).lastrowid)


async def alarms(user_id: Optional[int] = None) -> list:
    sql = "SELECT a.*, w.name, w.place_id FROM alarms a JOIN watches w USING (uid)"
    if user_id is None:
        return await query(sql)
    return await query(sql + " WHERE a.user_id = ? ORDER BY a.id", (user_id,))


async def delete_alarms(ids, user_id: Optional[int] = None) -> int:
    ids = list(ids)
    if not ids:
        return 0
    marks = ", ".join("?" * len(ids))
    if user_id is None:
        return await execute(f"DELETE FROM alarms WHERE id IN ({marks})", ids)
    return await execute(f"DELETE FROM alarms WHERE user_id = ? AND id IN ({marks})", [user_id] + ids)


# ------------------------------------------------------------------ /remind


async def add_reminder(user_id: int, channel_id: int, due: int, message: str) -> int:
    return await transact(lambda c: c.execute(
        "INSERT INTO reminders (user_id, channel_id, due, message, at) VALUES (?, ?, ?, ?, ?)",
        (user_id, channel_id, due, message, int(time.time())),
    ).lastrowid)


async def reminders(user_id: int) -> list:
    return await query("SELECT * FROM reminders WHERE user_id = ? ORDER BY due", (user_id,))


async def pop_due_reminders(now: int) -> list:
    """Reminders that are due, removed in the same transaction (so each one fires exactly once)."""
    def work(c):
        rows = [dict(r) for r in c.execute("SELECT * FROM reminders WHERE due <= ? ORDER BY due", (now,))]
        c.execute("DELETE FROM reminders WHERE due <= ?", (now,))
        return rows
    return await transact(work)


async def delete_reminder(rid: int, user_id: Optional[int] = None) -> bool:
    if user_id is None:
        return bool(await execute("DELETE FROM reminders WHERE id = ?", (rid,)))
    return bool(await execute("DELETE FROM reminders WHERE id = ? AND user_id = ?", (rid, user_id)))


# ------------------------------------------------------------------ housekeeping


async def maintenance():
    now = int(time.time())
    expired = [u for u, r in _claims.items() if not r["ch"] and now - r["t"] >= CLAIM_TTL]
    for u in expired:
        _claims.pop(u, None)
    for cache, ttl in ((_has, DISCORD_HAS_TTL), (_none, DISCORD_NONE_TTL)):
        for u in [u for u, v in cache.items() if now - (v[0] if isinstance(v, tuple) else v) >= ttl]:
            del cache[u]
    await transact(lambda c: [
        c.execute("DELETE FROM claims WHERE channel_id IS NULL AND at < ?", (now - CLAIM_TTL,)),
        c.execute("DELETE FROM games WHERE seen < ?", (now - POOL_KEEP,)),
        c.execute("DELETE FROM samples WHERE ts < ?", (now - SAMPLE_KEEP,)),
        c.execute("DELETE FROM posted WHERE at < ?", (now - POSTED_KEEP,)),
        c.execute("DELETE FROM discord_cache WHERE (links IS NULL AND found_at < ?) OR found_at < ?",
                  (now - DISCORD_NONE_TTL, now - DISCORD_HAS_TTL)),
        c.execute("DELETE FROM never WHERE uid IN (SELECT uid FROM never ORDER BY at DESC LIMIT -1 OFFSET ?)", (NEVER_MAX,)),
        c.execute("DELETE FROM submissions WHERE channel_id IS NULL AND closed_at IS NULL AND submitted_at < ?",
                  (now - STALE_SUBMISSION,)),
    ])
    if expired:
        print(f"[db] {len(expired)} claim(s) expired")


async def maintenance_loop():
    while True:
        await asyncio.sleep(MAINTENANCE_SECONDS)
        try:
            await flush()
            await maintenance()
        except asyncio.CancelledError:
            raise
        except Exception:
            traceback.print_exc()
