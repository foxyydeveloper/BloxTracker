"""All storage for the bot: one SQLite file (standard library, no server, no extra install).

Replaces Firebase and the old JSON files. Hot lookups (Discord checks, posted games) are
mirrored in memory and written through, so drawing a card or running a scan never waits on the disk.

    submissions    scouted games and their tickets
    discord_cache  games checked for a Discord link
    never          games too old / too visited for every feed
    posted         games already posted in each feed channel
    games          compact pool of recently seen games, filtered with SQL by /search
    watches, watchers, samples, alarms    /watch CCU history, who watches what, CCU alarms
    reminders      /remind
    claimed_games  the claim system: the latest claim of each game (card link, scout, time)
    dm_log         every "marked as DMed" ever made: game link, scout id, time
    game_gcs       /mark: one row per mark (status GC / Denied / Deal done, studio optional; a game can have several)
    receipts       /add-receipt: payments owed to a scout (pending / paid / cancelled)
    invoices       /invoice: proof of every payment made (holds names and emails: keep bot.db private)
    gc_invites     /gc-invite: every group chat invite sent, to whom and for which studio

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
DISCORD_HAS_TTL = 24 * 3600  # a Discord link found for a game is reused this long
DISCORD_NONE_TTL = 6 * 3600  # a game found without Discord is not re-checked this long
POOL_KEEP = 7 * 24 * 3600  # /search pool: games not seen for this long are dropped (a wider pool = more games /search can use)
CLAIM_LOCK = 72 * 3600  # a DMed game can be claimed again after this long (games marked GC stay locked)
POSTED_KEEP = 90 * 86400  # posted-game memory per channel
SAMPLE_KEEP = 14 * 86400  # /watch CCU samples
NEVER_MAX = 300_000  # permanently rejected game ids kept
STALE_SUBMISSION = 300  # a submission that never got a ticket (crash) stops blocking after this
MAINTENANCE_SECONDS = 600
AUTO_TRACK_MIN_CCU = 10  # games seen with a CCU in [MIN, MAX] are tracked automatically (every search, Discord or not)
AUTO_TRACK_MAX_CCU = 1_000_000
AUTO_TRACK_GRACE = 3 * 86400  # an auto-tracked game that stays below the minimum this long is dropped
MAX_AUTO_TRACK = 500_000
LOW_CCU_RECHECK = 30 * 60  # a rejected-for-feeds game seen below the minimum is not re-fetched for this long
DISCORD_REMIND_KEEP = 30 * 86400  # /remind-on-discord waits this long for a game to link a Discord
GROWTH_DAYS = (1, 7)
GROWTH_TOL = (2 * 3600, 6 * 3600)  # how far from "exactly 1d / 7d ago" a saved sample may be
POOL_CCU_SLACK = (0.5, 2.0)  # pool CCU may be hours old: look at a wider CCU band, then re-check live

CCU_HISTORY_RESET_ID = "2026-12-03"  # change this value to delete ALL saved CCU history once more on the next start (watches, alarms etc. stay)

SCHEMA = """
DROP TABLE IF EXISTS claims;  -- the old Messaged / claim system is gone
CREATE TABLE IF NOT EXISTS submissions (
    uid INTEGER PRIMARY KEY, name TEXT NOT NULL, place_id INTEGER NOT NULL, owner_id INTEGER, owner_name TEXT,
    owner_discord_id INTEGER NOT NULL, deal TEXT NOT NULL, scout_id INTEGER NOT NULL, submitted_at INTEGER NOT NULL,
    channel_id INTEGER, closed_at INTEGER, closed_by INTEGER, note TEXT);
CREATE INDEX IF NOT EXISTS submissions_channel ON submissions(channel_id);
CREATE TABLE IF NOT EXISTS discord_cache (uid INTEGER PRIMARY KEY, found_at INTEGER NOT NULL, links TEXT);
CREATE TABLE IF NOT EXISTS never (uid INTEGER PRIMARY KEY, at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS posted (
    channel_id INTEGER NOT NULL, uid INTEGER NOT NULL, at INTEGER NOT NULL, PRIMARY KEY (channel_id, uid)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS games (
    uid INTEGER PRIMARY KEY, name TEXT NOT NULL, ccu INTEGER NOT NULL, visits INTEGER NOT NULL,
    created INTEGER NOT NULL, seen INTEGER NOT NULL, updated INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS games_ccu ON games(ccu);
CREATE INDEX IF NOT EXISTS games_seen ON games(seen);
CREATE INDEX IF NOT EXISTS never_at ON never(at);
CREATE INDEX IF NOT EXISTS posted_at ON posted(at);
CREATE TABLE IF NOT EXISTS watches (
    uid INTEGER PRIMARY KEY, name TEXT NOT NULL, place_id INTEGER NOT NULL, added_by INTEGER NOT NULL,
    added_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS watchers (
    uid INTEGER NOT NULL, user_id INTEGER NOT NULL, PRIMARY KEY (uid, user_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS watchers_user ON watchers(user_id);
CREATE TABLE IF NOT EXISTS samples (
    uid INTEGER NOT NULL, ts INTEGER NOT NULL, ccu INTEGER NOT NULL, PRIMARY KEY (uid, ts)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS samples_ts ON samples(ts);
CREATE TABLE IF NOT EXISTS alarms (
    id INTEGER PRIMARY KEY AUTOINCREMENT, uid INTEGER NOT NULL, user_id INTEGER NOT NULL,
    channel_id INTEGER NOT NULL, above INTEGER NOT NULL, threshold INTEGER NOT NULL, at INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS alarms_uid ON alarms(uid);
CREATE TABLE IF NOT EXISTS reminders (
    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, channel_id INTEGER NOT NULL,
    due INTEGER NOT NULL, message TEXT NOT NULL, at INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS reminders_due ON reminders(due);
CREATE TABLE IF NOT EXISTS discord_waiting (
    id INTEGER PRIMARY KEY AUTOINCREMENT, uid INTEGER NOT NULL, user_id INTEGER NOT NULL, channel_id INTEGER NOT NULL,
    name TEXT NOT NULL, place_id INTEGER NOT NULL, at INTEGER NOT NULL, UNIQUE(uid, user_id));
CREATE INDEX IF NOT EXISTS discord_waiting_uid ON discord_waiting(uid);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
DROP TABLE IF EXISTS game_claims;  -- the old /claim system is gone
CREATE TABLE IF NOT EXISTS claimed_games (
    uid INTEGER PRIMARY KEY, name TEXT NOT NULL, place_id INTEGER NOT NULL, game_url TEXT NOT NULL,
    scout_id INTEGER NOT NULL, claimed_at INTEGER NOT NULL, channel_id INTEGER, message_id INTEGER,
    card_url TEXT);
CREATE INDEX IF NOT EXISTS claimed_games_place ON claimed_games(place_id);
DROP INDEX IF EXISTS claimed_games_thread;
CREATE INDEX IF NOT EXISTS claimed_games_scout ON claimed_games(scout_id);
CREATE TABLE IF NOT EXISTS dm_log (
    uid INTEGER NOT NULL, game_url TEXT NOT NULL, scout_id INTEGER NOT NULL, at INTEGER NOT NULL, PRIMARY KEY (uid, at)
) WITHOUT ROWID;
INSERT OR IGNORE INTO dm_log SELECT uid, game_url, scout_id, claimed_at FROM claimed_games WHERE message_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS game_gcs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, uid INTEGER NOT NULL, studio TEXT NOT NULL DEFAULT '' COLLATE NOCASE,
    status TEXT NOT NULL DEFAULT 'GC' COLLATE NOCASE,
    marked_by INTEGER NOT NULL, marked_at INTEGER NOT NULL, UNIQUE(uid, studio, status));
CREATE INDEX IF NOT EXISTS game_gcs_at ON game_gcs(marked_at);
CREATE TABLE IF NOT EXISTS receipts (
    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, user_name TEXT NOT NULL,
    amount INTEGER NOT NULL, currency TEXT NOT NULL, note TEXT, status TEXT NOT NULL DEFAULT 'pending',
    added_by INTEGER NOT NULL, added_at INTEGER NOT NULL, closed_by INTEGER, closed_at INTEGER);
CREATE INDEX IF NOT EXISTS receipts_user ON receipts(user_id, status);
CREATE TABLE IF NOT EXISTS invoices (
    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, user_name TEXT NOT NULL,
    amount INTEGER NOT NULL, currency TEXT NOT NULL, mode TEXT NOT NULL, email TEXT NOT NULL, real_name TEXT NOT NULL,
    note TEXT, receipt_id INTEGER, issued_by INTEGER NOT NULL, issued_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS gc_invites (
    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, user_name TEXT NOT NULL, studio TEXT NOT NULL,
    invite_url TEXT NOT NULL, game_uid INTEGER, game_name TEXT, delivered INTEGER NOT NULL DEFAULT 0,
    sent_by INTEGER NOT NULL, sent_at INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS gc_invites_user ON gc_invites(user_id);
"""

# ------------------------------------------------------------------ connection

_conn: Optional[sqlite3.Connection] = None
_rconn: Optional[sqlite3.Connection] = None  # second connection, reads only
_rlock = threading.Lock()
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


def _read(sql, args):
    with _rlock:
        return [dict(r) for r in _rconn.execute(sql, args)]


async def query(sql: str, args=()) -> list:
    """Reads use their own connection (WAL lets them run while the feed is writing), so commands never queue behind a scan."""
    if _rconn is None:
        return await transact(lambda c: [dict(r) for r in c.execute(sql, args)])
    return await asyncio.to_thread(_read, sql, args)


async def execute(sql: str, args=()) -> int:
    """Returns the number of rows changed."""
    return await transact(lambda c: c.execute(sql, args).rowcount)


async def execute_many(sql: str, rows, chunk: int = 0) -> None:
    """chunk > 0 writes in slices, letting other commands use the database in between (big scans can't freeze them)."""
    rows = list(rows)
    if not rows:
        return
    if chunk <= 0 or len(rows) <= chunk:
        await transact(lambda c: c.executemany(sql, rows))
        return
    for i in range(0, len(rows), chunk):
        part = rows[i : i + chunk]
        await transact(lambda c, part=part: c.executemany(sql, part))


# ------------------------------------------------------------------ memory mirrors

_has: dict = {}  # uid -> (epoch, links)   games found WITH a Discord link
_none: dict = {}  # uid -> epoch           games found without one
_never: set = set()
_posted: dict = {}  # channel id -> set of uids
_dirty_discord: set = set()
_never_new: list = []
_posted_new: list = []


def _connect():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA temp_store=MEMORY")
    conn.execute("PRAGMA cache_size=-131072")  # 128 MB page cache (plenty of RAM)
    conn.execute("PRAGMA mmap_size=268435456")  # read the file straight from memory
    first_time = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'watchers'").fetchone() is None
    conn.executescript(SCHEMA)
    if "thread_url" in {r["name"] for r in conn.execute("PRAGMA table_info(claimed_games)")}:  # claims had threads before
        conn.execute("ALTER TABLE claimed_games RENAME COLUMN thread_url TO card_url")
    if "note" not in {r["name"] for r in conn.execute("PRAGMA table_info(submissions)")}:  # /submit-game had no message before
        conn.execute("ALTER TABLE submissions ADD COLUMN note TEXT")
    if "status" not in {r["name"] for r in conn.execute("PRAGMA table_info(game_gcs)")}:
        # /mark used to only make GCs, always with a studio: rebuild the table (every old row becomes status 'GC')
        conn.executescript(
            "ALTER TABLE game_gcs RENAME TO game_gcs_old;"
            "CREATE TABLE game_gcs ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, uid INTEGER NOT NULL, studio TEXT NOT NULL DEFAULT '' COLLATE NOCASE, "
            "status TEXT NOT NULL DEFAULT 'GC' COLLATE NOCASE, "
            "marked_by INTEGER NOT NULL, marked_at INTEGER NOT NULL, UNIQUE(uid, studio, status));"
            "INSERT INTO game_gcs (id, uid, studio, status, marked_by, marked_at) "
            "SELECT id, uid, studio, 'GC', marked_by, marked_at FROM game_gcs_old;"
            "DROP TABLE game_gcs_old;"
            "CREATE INDEX IF NOT EXISTS game_gcs_at ON game_gcs(marked_at);"
        )
    if "updated" not in {r["name"] for r in conn.execute("PRAGMA table_info(games)")}:  # the pool had no update date before
        conn.execute("ALTER TABLE games ADD COLUMN updated INTEGER NOT NULL DEFAULT 0")  # 0 = not read yet
    if first_time:  # games watched before per-person watching existed belong to the person who added them
        conn.execute("INSERT OR IGNORE INTO watchers SELECT uid, added_by FROM watches WHERE added_by != 0")
    conn.commit()
    row = conn.execute("SELECT value FROM meta WHERE key = 'ccu_history_reset'").fetchone()
    if row is None or row[0] != CCU_HISTORY_RESET_ID:  # once: wipe all saved CCU history, keep every watch and alarm
        gone = conn.execute("DELETE FROM samples").rowcount
        conn.execute("UPDATE watches SET added_at = ? WHERE added_by = 0", (int(time.time()),))  # auto-tracked games get a fresh grace period
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('ccu_history_reset', ?)", (CCU_HISTORY_RESET_ID,))
        conn.commit()
        print(f"[db] CCU history reset: deleted {gone:,} saved samples")
        try:  # hand the disk space back (harmless if it fails, e.g. no free space: the data is already gone)
            conn.execute("VACUUM")
        except sqlite3.Error as e:
            print(f"[db] VACUUM skipped: {e!r}")
    return conn


def _connect_reader():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    conn.execute("PRAGMA temp_store=MEMORY")
    conn.execute("PRAGMA cache_size=-65536")
    conn.execute("PRAGMA mmap_size=268435456")
    return conn


async def init(never_limits: tuple = (float("inf"), float("inf"))):
    """Opens the database and loads the hot data into memory. never_limits = (max age days, max visits)
    of the feeds: the 'never' list is only trusted if those limits did not get wider since it was saved."""
    global _conn, _rconn
    _conn = await asyncio.to_thread(_connect)
    await transact(_import_legacy)
    _rconn = await asyncio.to_thread(_connect_reader)
    now = time.time()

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
        f"[db] {DB_PATH}: {len(_has)}+{len(_none)} Discord checks, "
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
            conn.executemany("INSERT OR IGNORE INTO submissions (uid, name, place_id, owner_id, owner_name, owner_discord_id, deal, "
                             "scout_id, submitted_at, channel_id, closed_at, closed_by) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", rows)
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
    global _rconn
    if _rconn is not None:
        await asyncio.to_thread(_rconn.close)
        _rconn = None
    if _conn is not None:
        await asyncio.to_thread(_conn.close)


# ------------------------------------------------------------------ submissions

_SUB_COLS = ("uid", "name", "place_id", "owner_id", "owner_name", "owner_discord_id", "deal", "scout_id", "submitted_at", "note")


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


async def attach_ticket(uid, channel_id: int):
    """The ticket exists: remember its channel (the game can't be submitted again until it closes)."""
    await execute("UPDATE submissions SET channel_id = ? WHERE uid = ?", (channel_id, int(uid)))


async def close_submission(uid, closed_by: int):
    """Ticket closed: the game can be submitted again."""
    await execute("UPDATE submissions SET closed_at = ?, closed_by = ?, channel_id = NULL WHERE uid = ?",
                  (int(time.time()), closed_by, int(uid)))


async def delete_submission(uid) -> bool:
    return bool(await execute("DELETE FROM submissions WHERE uid = ?", (int(uid),)))


# ------------------------------------------------------------------ claim system (+ /mark GCs)

_CLAIM_COLS = ("uid", "name", "place_id", "game_url", "scout_id", "claimed_at")


async def meta_get(key: str) -> Optional[str]:
    row = await _one("SELECT value FROM meta WHERE key = ?", (key,))
    return row["value"] if row else None


async def meta_set(key: str, value: str):
    await execute("INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)", (key, value))


async def claim(uid) -> Optional[dict]:
    return await _one("SELECT * FROM claimed_games WHERE uid = ?", (int(uid),))


async def claim_by_place(place_id) -> Optional[dict]:
    return await _one("SELECT * FROM claimed_games WHERE place_id = ?", (int(place_id),))


async def begin_claim(rec: dict) -> Optional[dict]:
    """Saves a new claim unless the game is locked (DMed in the last CLAIM_LOCK seconds, or marked GC).
    None = saved, else the claim that blocks it. One statement on the primary key, so two scouts claiming at the same moment can't both get through.
    A claim that never got its card (crash) stops blocking after STALE_SUBMISSION seconds."""
    sets = ", ".join(f"{c} = excluded.{c}" for c in _CLAIM_COLS[1:])
    sql = (
        f"INSERT INTO claimed_games ({', '.join(_CLAIM_COLS)}) VALUES ({', '.join('?' * len(_CLAIM_COLS))}) "
        f"ON CONFLICT(uid) DO UPDATE SET {sets}, channel_id = NULL, message_id = NULL, card_url = NULL "
        "WHERE (claimed_games.message_id IS NULL AND claimed_games.claimed_at < ?) "
        "OR (claimed_games.message_id IS NOT NULL AND claimed_games.claimed_at <= ? "
        "AND NOT EXISTS (SELECT 1 FROM game_gcs g WHERE g.uid = claimed_games.uid AND g.status = 'GC'))"
    )
    now = int(time.time())
    changed = await execute(sql, [rec[c] for c in _CLAIM_COLS] + [now - STALE_SUBMISSION, now - CLAIM_LOCK])
    return None if changed else await claim(rec["uid"])


async def attach_claim_card(uid, channel_id: int, message_id: int, card_url: str):
    """The game card is posted: the claim is complete, so it is also written to the DM log."""
    def work(c):
        c.execute(
            "UPDATE claimed_games SET channel_id = ?, message_id = ?, card_url = ? WHERE uid = ?",
            (channel_id, message_id, card_url, int(uid)),
        )
        c.execute(
            "INSERT OR IGNORE INTO dm_log SELECT uid, game_url, scout_id, claimed_at FROM claimed_games WHERE uid = ?",
            (int(uid),),
        )

    await transact(work)


async def abort_claim(uid):
    """The card couldn't be posted: forget the claim so the game can be claimed again."""
    await execute("DELETE FROM claimed_games WHERE uid = ? AND message_id IS NULL", (int(uid),))


async def claim_locked(rec: Optional[dict]) -> bool:
    """True while this claim stops anyone from claiming the game again."""
    if not rec:
        return False
    return time.time() - rec["claimed_at"] < CLAIM_LOCK or bool(await gcs_for(rec["uid"], "GC"))  # only a GC keeps it locked


async def locked_uids() -> set:
    """Universe ids nobody can claim right now (DMed in the last CLAIM_LOCK seconds, or marked GC). /search skips them."""
    rows = await query(
        "SELECT uid FROM claimed_games WHERE claimed_at > ? "
        "UNION SELECT uid FROM game_gcs WHERE status = 'GC'",
        (int(time.time()) - CLAIM_LOCK,),
    )
    return {r["uid"] for r in rows}


async def find_claims(text: str, limit: int = 25) -> list:
    """Fully claimed games matching a name (or id) for the /mark list, newest claim first, with the statuses
    already marked on them (e.g. 'GC,Denied', or None)."""
    text = text.lower().strip()
    return await query(
        "SELECT c.uid, c.name, (SELECT group_concat(DISTINCT g.status) FROM game_gcs g WHERE g.uid = c.uid) AS statuses "
        "FROM claimed_games c "
        "WHERE c.message_id IS NOT NULL AND (? = '' OR instr(lower(c.name), ?) > 0 OR instr(CAST(c.uid AS TEXT), ?) > 0) "
        "ORDER BY c.claimed_at DESC LIMIT ?",
        (text, text, text, limit),
    )


async def add_gc(uid, studio: str, by: int, status: str = "GC") -> bool:
    """True if saved, False if this game already has that status with that studio (case-insensitive; studio '' = none)."""
    return bool(await execute(
        "INSERT OR IGNORE INTO game_gcs (uid, studio, status, marked_by, marked_at) VALUES (?, ?, ?, ?, ?)",
        (int(uid), studio or "", status, by, int(time.time())),
    ))


async def gcs_for(uid, status: Optional[str] = None) -> list:
    """Every mark on a game (GC / Denied / Deal done), or only those with `status`."""
    if status is None:
        return await query("SELECT * FROM game_gcs WHERE uid = ? ORDER BY id", (int(uid),))
    return await query("SELECT * FROM game_gcs WHERE uid = ? AND status = ? ORDER BY id", (int(uid), status))


async def gcs_between(start: int, end: int) -> list:
    """Every GC made in [start, end) (epoch seconds), oldest first, with the game card link. Denied / Deal done marks are not logged."""
    return await query(
        "SELECT g.id, g.uid, g.studio, g.marked_by, g.marked_at, c.name, c.card_url FROM game_gcs g "
        "JOIN claimed_games c ON c.uid = g.uid WHERE g.status = 'GC' AND g.marked_at >= ? AND g.marked_at < ? AND c.card_url IS NOT NULL "
        "ORDER BY g.marked_at, g.id",
        (start, end),
    )


# ------------------------------------------------------------------ payments (/add-receipt, /invoice)
# Amounts are whole numbers of the smallest unit (cents / paise / hundredths of a Robux), so sums never drift.


def _insert(c, table: str, row: dict) -> int:
    """`table` and the column names always come from this file, never from a user."""
    return c.execute(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", list(row.values())).lastrowid


def _filters(**equals) -> tuple:
    """(" WHERE a = ? AND ...", values) for the filters that are not None."""
    used = {column: value for column, value in equals.items() if value is not None}
    return (" WHERE " + " AND ".join(f"{column} = ?" for column in used) if used else ""), list(used.values())


async def add_receipt(row: dict) -> int:
    return await transact(lambda c: _insert(c, "receipts", row))


async def receipts(user_id: Optional[int] = None, status: Optional[str] = None, limit: int = 15) -> list:
    """Newest first."""
    where, args = _filters(user_id=user_id, status=status)
    return await query(f"SELECT * FROM receipts{where} ORDER BY id DESC LIMIT ?", args + [limit])


async def receipt_totals(user_id: Optional[int] = None, status: Optional[str] = None) -> list:
    """[{currency, amount, n}] over every matching receipt."""
    where, args = _filters(user_id=user_id, status=status)
    return await query(f"SELECT currency, SUM(amount) AS amount, COUNT(*) AS n FROM receipts{where} GROUP BY currency", args)


async def close_receipt(receipt_id: int, status: str, by: int) -> bool:
    """Marks a PENDING receipt as paid / cancelled. False if it doesn't exist or was already closed."""
    return bool(await execute(
        "UPDATE receipts SET status = ?, closed_by = ?, closed_at = ? WHERE id = ? AND status = 'pending'",
        (status, by, int(time.time()), receipt_id),
    ))


async def add_invoice(row: dict) -> Optional[int]:
    """Saves an invoice -> its number. With row['receipt_id'] the receipt is marked paid in the same transaction;
    None (nothing saved) if that receipt isn't pending for this person with this exact amount and currency."""
    def work(c):
        if row.get("receipt_id") is not None and not c.execute(
            "UPDATE receipts SET status = 'paid', closed_by = ?, closed_at = ? "
            "WHERE id = ? AND status = 'pending' AND user_id = ? AND amount = ? AND currency = ?",
            (row["issued_by"], row["issued_at"], row["receipt_id"], row["user_id"], row["amount"], row["currency"]),
        ).rowcount:
            return None
        return _insert(c, "invoices", row)

    return await transact(work)


# ------------------------------------------------------------------ /gc-invite


async def add_gc_invite(row: dict) -> int:
    return await transact(lambda c: _insert(c, "gc_invites", row))


async def mark_gc_delivered(invite_id: int):
    await execute("UPDATE gc_invites SET delivered = 1 WHERE id = ?", (invite_id,))


async def gc_invites(user_id: Optional[int] = None, studio: Optional[str] = None, limit: int = 15) -> tuple:
    """-> (newest matching invites, how many match in total). The studio is matched ignoring capitals."""
    where, args = _filters(user_id=user_id)
    if studio:
        where += (" AND " if where else " WHERE ") + "studio = ? COLLATE NOCASE"
        args.append(studio)
    rows = await query(f"SELECT * FROM gc_invites{where} ORDER BY id DESC LIMIT ?", args + [limit])
    total = (await query(f"SELECT COUNT(*) AS n FROM gc_invites{where}", args))[0]["n"]
    return rows, total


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


_low_seen: dict = {}  # uid -> time: games seen below AUTO_TRACK_MIN_CCU (not worth re-fetching right away)


def remember_low(uids):
    now = time.time()
    if len(_low_seen) > 500_000:
        _low_seen.clear()
    for u in uids:
        _low_seen[u] = now


def recently_low(uid) -> bool:
    t = _low_seen.get(uid)
    return t is not None and time.time() - t < LOW_CCU_RECHECK


async def tracked_ids() -> set:
    """Universe ids that already have their CCU sampled every 15 minutes."""
    return {r["uid"] for r in await query("SELECT uid FROM watches")}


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
    """rows: (uid, name casefolded, ccu, visits, created epoch, seen epoch, updated epoch)."""
    await execute_many(
        "INSERT INTO games (uid, name, ccu, visits, created, seen, updated) VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(uid) DO UPDATE SET "
        "name = excluded.name, ccu = excluded.ccu, visits = excluded.visits, created = excluded.created, seen = excluded.seen, updated = excluded.updated",
        rows, chunk=500,
    )


async def recent_ccu(since: int) -> dict:
    """uid -> CCU of the games read from Roblox since `since`."""
    return {r["uid"]: r["ccu"] for r in await query("SELECT uid, ccu FROM games WHERE seen >= ?", (since,))}


async def search_pool(ccu: tuple, visits: tuple, updated: Optional[tuple], keywords: tuple, limit: int,
                      match_all: bool = False, exclude: tuple = ()) -> list:
    """Universe ids of recently seen games that COULD fit (CCU band widened, visits only upper-bounded because
    they only grow). Games already known to HAVE a Discord come first (they cost no lookups), then the rest,
    closest to the middle of the CCU range first. Games known to have no Discord are left out.
    keywords: any of them (or all of them with match_all) must be in the name; none of `exclude` may be."""
    await flush()  # so Discord answers found a moment ago count as known
    now = time.time()
    mid = (ccu[0] + ccu[1]) / 2
    where = [
        "g.seen >= ?", "g.ccu BETWEEN ? AND ?", "g.visits <= ?",
        "NOT (d.uid IS NOT NULL AND d.links IS NULL AND d.found_at >= ?)",
    ]
    args = [now - POOL_KEEP, int(ccu[0] * POOL_CCU_SLACK[0]), int(ccu[1] * POOL_CCU_SLACK[1]) + 1, visits[1],
            now - DISCORD_NONE_TTL]
    if updated is not None:  # a saved date can only be older than the real one, so look back further and re-check live
        where.append("(g.updated = 0 OR g.updated BETWEEN ? AND ?)")
        args += [now - updated[1] * 86400 - POOL_KEEP, now - updated[0] * 86400]
    if keywords:
        where.append("(" + (" AND " if match_all else " OR ").join("instr(g.name, ?) > 0" for _ in keywords) + ")")
        args += list(keywords)
    for word in exclude:
        where.append("instr(g.name, ?) = 0")
        args.append(word)
    rows = await query(
        "SELECT g.uid FROM games g LEFT JOIN discord_cache d ON d.uid = g.uid "
        f"WHERE {' AND '.join(where)} "
        "ORDER BY (d.links IS NOT NULL AND d.found_at >= ?) DESC, ABS(g.ccu - ?) LIMIT ?",
        args + [now - DISCORD_HAS_TTL, mid, limit],
    )
    return [r["uid"] for r in rows]


async def pool_names(ccu: tuple, limit: int = 400, updated: Optional[tuple] = None) -> list:
    """Casefolded names of a random sample of recently seen games around a CCU range (and last-update range): the words in
    them are what games like these are called, which makes good search words for /search."""
    now = time.time()
    where, args = ["seen >= ?", "ccu BETWEEN ? AND ?"], [now - POOL_KEEP, int(ccu[0] * POOL_CCU_SLACK[0]), int(ccu[1] * POOL_CCU_SLACK[1]) + 1]
    if updated is not None:
        where.append("updated BETWEEN ? AND ?")
        args += [now - updated[1] * 86400, now - updated[0] * 86400]
    rows = await query(f"SELECT name FROM games WHERE {' AND '.join(where)} ORDER BY RANDOM() LIMIT ?", args + [limit])
    return [r["name"] for r in rows]


# ------------------------------------------------------------------ /watch (with its CCU alarms)


async def add_watch(uid, name: str, place_id, user_id: int) -> bool:
    """True if the game is new on the watch list."""
    return bool(await execute(
        "INSERT OR IGNORE INTO watches VALUES (?, ?, ?, ?, ?)", (int(uid), name, int(place_id), user_id, int(time.time()))
    ))


async def unwatch(uid, user_id: int) -> bool:
    """Removes ONE person's watch (and their alarms on it). The game's saved CCU is only deleted when nobody
    watches it any more. False if this person wasn't watching it."""
    uid = int(uid)

    def work(c):
        if not c.execute("DELETE FROM watchers WHERE uid = ? AND user_id = ?", (uid, user_id)).rowcount:
            return 0
        c.execute("DELETE FROM alarms WHERE uid = ? AND user_id = ?", (uid, user_id))
        if not c.execute("SELECT 1 FROM watchers WHERE uid = ?", (uid,)).fetchone():
            c.execute("DELETE FROM watches WHERE uid = ?", (uid,))
            c.execute("DELETE FROM samples WHERE uid = ?", (uid,))
            c.execute("DELETE FROM alarms WHERE uid = ?", (uid,))
        return 1

    return bool(await transact(work))


async def is_watching(uid, user_id: int) -> bool:
    return bool(await query("SELECT 1 FROM watchers WHERE uid = ? AND user_id = ?", (int(uid), user_id)))


async def add_watcher(uid, user_id: int):
    """This person now watches the game. A game that was only auto-tracked becomes manual (never auto-removed)."""
    def work(c):
        c.execute("INSERT OR IGNORE INTO watchers VALUES (?, ?)", (int(uid), user_id))
        c.execute("UPDATE watches SET added_by = ? WHERE uid = ? AND added_by = 0", (user_id, int(uid)))

    await transact(work)


async def user_watches(user_id: int) -> list:
    return await query("SELECT w.* FROM watches w JOIN watchers r USING (uid) WHERE r.user_id = ? ORDER BY w.name", (user_id,))


async def user_watch_count(user_id: int) -> int:
    return (await query("SELECT COUNT(*) AS n FROM watchers WHERE user_id = ?", (user_id,)))[0]["n"]


async def find_user_watches(user_id: int, text: str, limit: int = 25) -> list:
    """Only the games THIS person watches (for the pick lists)."""
    text = text.lower().strip()
    return await query(
        "SELECT w.uid, w.name FROM watches w JOIN watchers r USING (uid) WHERE r.user_id = ? "
        "AND (? = '' OR instr(lower(w.name), ?) > 0) ORDER BY w.name LIMIT ?", (user_id, text, text, limit)
    )


async def delete_user_alarms(uid, user_id: int) -> int:
    return await execute("DELETE FROM alarms WHERE uid = ? AND user_id = ?", (int(uid), user_id))


async def watches() -> list:
    return await query("SELECT * FROM watches ORDER BY added_at")


async def find_watches(text: str, limit: int = 25, manual_only: bool = False) -> list:
    text = text.lower().strip()
    return await query(
        "SELECT uid, name FROM watches WHERE (? = '' OR instr(lower(name), ?) > 0) AND (? = 0 OR added_by != 0) "
        "ORDER BY (added_by = 0), name LIMIT ?", (text, text, int(manual_only), limit)
    )


async def find_graph_games(user_id: int, text: str, limit: int = 25) -> list:
    """Tracked games matching a typed name (for /ccu-graph and /stats suggestions). Every word typed must
    appear in the name, in any order. Best first: exact name, names starting with it, this person's own games,
    then highest known CCU. Nothing typed = just this person's own games (never a scan of every tracked game)."""
    text = " ".join((text or "").lower().split())[:100]
    limit = max(1, min(int(limit), 50))
    if not text:
        return await query(
            "SELECT w.uid, w.name, w.place_id FROM watches w JOIN watchers r ON r.uid = w.uid "
            "WHERE r.user_id = ? ORDER BY w.name LIMIT ?", (user_id, limit),
        )
    words = text.split()[:6]
    where = " AND ".join("instr(lower(w.name), ?) > 0" for _ in words)
    # CCU comes from the games table (one primary-key lookup) instead of a sub-select on the samples of every match
    return await query(
        f"SELECT w.uid, w.name, w.place_id FROM watches w LEFT JOIN games g ON g.uid = w.uid WHERE {where} "
        "ORDER BY (lower(w.name) = ?) DESC, (instr(lower(w.name), ?) = 1) DESC, "
        "(w.uid IN (SELECT uid FROM watchers WHERE user_id = ?)) DESC, COALESCE(g.ccu, 0) DESC "
        "LIMIT ?",
        (*words, text, text, user_id, limit),
    )


SLOT = 15 * 60  # samples sit exactly on :00 :15 :30 :45


def slot_of(epoch: float) -> int:
    """The 15-minute mark an epoch belongs to (rounded down)."""
    return int(epoch) // SLOT * SLOT


async def add_samples(rows):
    """rows: (uid, epoch, ccu)."""
    await execute_many("INSERT OR REPLACE INTO samples VALUES (?, ?, ?)", rows, chunk=500)
    _rank_cache.clear()  # new samples: ranked lists must be rebuilt


async def samples_since(since: int, uids=None) -> dict:
    """uid -> [(epoch, ccu)] oldest first, for every watched game (or only `uids`)."""
    out: dict = {}
    if uids is None:
        sql, args = "SELECT uid, ts, ccu FROM samples WHERE ts >= ? ORDER BY uid, ts", [since]
    else:
        uids = [int(u) for u in uids]
        if not uids:
            return out
        sql = f"SELECT uid, ts, ccu FROM samples WHERE ts >= ? AND uid IN ({', '.join('?' * len(uids))}) ORDER BY uid, ts"
        args = [since] + uids
    for r in await query(sql, args):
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


# ------------------------------------------------------------------ auto-tracking, growth, /remind-on-discord


async def watch(uid) -> Optional[dict]:
    return await _one("SELECT * FROM watches WHERE uid = ?", (int(uid),))


async def claim_watch(uid, user_id: int):
    """Someone asked to watch a game that was only auto-tracked: it becomes theirs and is never auto-removed."""
    await execute("UPDATE watches SET added_by = ? WHERE uid = ? AND added_by = 0", (user_id, int(uid)))


async def auto_track(rows) -> int:
    """rows: (uid, name, place_id, ccu) of games seen above AUTO_TRACK_MIN_CCU. New ones join the watch list
    (added_by = 0) with a first sample, up to MAX_AUTO_TRACK. Returns how many were added."""
    rows = list(rows)
    if not rows:
        return 0
    now = int(time.time())

    def work(c):
        unique = {r[0]: r for r in rows}
        ids = list(unique)
        for i in range(0, len(ids), 500):  # look up only these games, never the whole watch list
            chunk = ids[i : i + 500]
            for (uid,) in c.execute(f"SELECT uid FROM watches WHERE uid IN ({', '.join('?' * len(chunk))})", chunk):
                unique.pop(uid, None)
        if not unique:
            return 0
        room = MAX_AUTO_TRACK - c.execute("SELECT COUNT(*) FROM watches WHERE added_by = 0").fetchone()[0]
        new = list(unique.values())[: max(0, room)]
        c.executemany("INSERT OR IGNORE INTO watches VALUES (?, ?, ?, 0, ?)", [(u, n, int(p), now) for u, n, p, _ in new])
        c.executemany("INSERT OR REPLACE INTO samples VALUES (?, ?, ?)", [(u, slot_of(now), ccu) for u, _, _, ccu in new])
        return len(new)

    return await transact(work)


def _prune_tracking(c, now: int):
    """Drops stale /remind-on-discord waits and auto-tracked games that haven't been above the minimum for a while."""
    c.execute("DELETE FROM discord_waiting WHERE at < ?", (now - DISCORD_REMIND_KEEP,))
    since = now - AUTO_TRACK_GRACE
    dead = [r[0] for r in c.execute(
        "SELECT w.uid FROM watches w WHERE w.added_by = 0 AND w.added_at < ? AND NOT EXISTS "
        "(SELECT 1 FROM samples s WHERE s.uid = w.uid AND s.ts >= ? AND s.ccu >= ?)",
        (since, since, AUTO_TRACK_MIN_CCU),
    )]
    c.executemany("DELETE FROM samples WHERE uid = ?", [(u,) for u in dead])
    c.executemany("DELETE FROM watches WHERE uid = ?", [(u,) for u in dead])


async def samples_for(uid, since: int) -> list:
    """[(epoch, ccu)] oldest first for one game."""
    rows = await query("SELECT ts, ccu FROM samples WHERE uid = ? AND ts >= ? ORDER BY ts", (int(uid), since))
    return [(r["ts"], r["ccu"]) for r in rows]


async def growth_baselines(uids, now: Optional[int] = None) -> dict:
    """uid -> [ccu about 1 day ago, ccu about 7 days ago] (None where there is no sample close enough)."""
    uids = [int(u) for u in uids]
    now = int(now or time.time())
    out = {u: [None, None] for u in uids}
    for i in range(0, len(uids), 400):
        chunk = uids[i : i + 400]
        marks = ", ".join("?" * len(chunk))
        for slot, (days, tol) in enumerate(zip(GROWTH_DAYS, GROWTH_TOL)):
            target = now - days * 86400
            best: dict = {}
            for r in await query(
                f"SELECT uid, ts, ccu FROM samples WHERE uid IN ({marks}) AND ts BETWEEN ? AND ?",
                chunk + [target - tol, target + tol],
            ):
                gap = abs(r["ts"] - target)
                if r["uid"] not in best or gap < best[r["uid"]][0]:
                    best[r["uid"]] = (gap, r["ccu"])
            for u, (_gap, ccu) in best.items():
                out[u][slot] = ccu
    return out


async def add_discord_wait(uid, user_id: int, channel_id: int, name: str, place_id, limit: int) -> str:
    """'added' | 'exists' | 'full'."""
    def work(c):
        if c.execute("SELECT 1 FROM discord_waiting WHERE uid = ? AND user_id = ?", (int(uid), user_id)).fetchone():
            return "exists"
        if c.execute("SELECT COUNT(*) FROM discord_waiting WHERE user_id = ?", (user_id,)).fetchone()[0] >= limit:
            return "full"
        c.execute(
            "INSERT INTO discord_waiting (uid, user_id, channel_id, name, place_id, at) VALUES (?, ?, ?, ?, ?, ?)",
            (int(uid), user_id, channel_id, name, int(place_id), int(time.time())),
        )
        return "added"

    return await transact(work)


async def discord_waiting(user_id: int) -> list:
    return await query("SELECT * FROM discord_waiting WHERE user_id = ? ORDER BY id", (user_id,))


async def discord_waiting_uids() -> set:
    return {r["uid"] for r in await query("SELECT DISTINCT uid FROM discord_waiting")}


async def pop_discord_waiting(uid) -> list:
    """Everyone waiting on this game, removed in the same transaction (each one is told exactly once)."""
    def work(c):
        rows = [dict(r) for r in c.execute("SELECT * FROM discord_waiting WHERE uid = ?", (int(uid),))]
        c.execute("DELETE FROM discord_waiting WHERE uid = ?", (int(uid),))
        return rows

    return await transact(work)


async def delete_discord_wait(rid: int, user_id: Optional[int] = None) -> bool:
    if user_id is None:
        return bool(await execute("DELETE FROM discord_waiting WHERE id = ?", (rid,)))
    return bool(await execute("DELETE FROM discord_waiting WHERE id = ? AND user_id = ?", (rid, user_id)))


# ------------------------------------------------------------------ ranked lists (/top, /games)

CUR_WINDOW = 40 * 60  # a game's "current" CCU is its newest sample from the last 40 minutes
RANK_SORTS = {
    "ccu": "ccu DESC",
    "growth_1d": "g1 DESC",
    "growth_7d": "g7 DESC",
    "visits": "(visits IS NULL), visits DESC",
    "newest": "(created IS NULL), created DESC",
}


RANK_CACHE_TTL = 60  # seconds a ranked list is reused: the samples only change every 15 minutes
RANK_CACHE_MAX = 64
_rank_cache: dict = {}  # repr(params) -> (monotonic time, rows)


def _query_fresh(sql: str, args) -> list:
    """A heavy read on its own connection, so it never holds up the small lookups on the shared reader."""
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA temp_store=MEMORY")
        return [dict(r) for r in conn.execute(sql, args)]
    finally:
        conn.close()


async def ranked_games(ccu=None, visits=None, days=None, keywords=(), sort: str = "ccu", min_growth=None,
                       min_base: int = 20, limit: int = 500) -> list:
    """Tracked games ranked from the saved 15-minute samples.
    Each row: uid, name, place_id, ccu (newest sample), ts, visits / created (None if the game isn't in the pool yet),
    g1 / g7 = CCU growth in % over ~1 day / ~7 days (None when there is no sample close enough, or the old CCU
    was below `min_base`, which keeps 3 -> 30 CCU from topping a growth ranking).
    ccu / visits = (min, max), days = (min age, max age) in days, keywords = any word in the name.
    Growth sorts only return games that HAVE that growth; min_growth (%) applies to the sort's period (7d for growth_7d, else 1d)."""
    cache_key = repr((ccu, visits, days, tuple(keywords or ()), sort, min_growth, int(min_base), int(limit)))
    if (hit := _rank_cache.get(cache_key)) and time.monotonic() - hit[0] < RANK_CACHE_TTL:
        return list(hit[1])  # the same list asked again within a minute: instant
    now = int(time.time())
    order = RANK_SORTS.get(sort, RANK_SORTS["ccu"])
    args: dict = {
        "cur": now - CUR_WINDOW, "base": int(min_base), "limit": int(limit),
        "t1": now - 86400 * GROWTH_DAYS[0], "t7": now - 86400 * GROWTH_DAYS[1],
    }
    args["t1lo"], args["t1hi"] = args["t1"] - GROWTH_TOL[0], args["t1"] + GROWTH_TOL[0]
    args["t7lo"], args["t7hi"] = args["t7"] - GROWTH_TOL[1], args["t7"] + GROWTH_TOL[1]
    conds = ["1"]
    if ccu:
        conds.append("ccu BETWEEN :ccu_lo AND :ccu_hi")
        args["ccu_lo"], args["ccu_hi"] = ccu
    if visits:
        conds.append("visits BETWEEN :vis_lo AND :vis_hi")
        args["vis_lo"], args["vis_hi"] = visits
    if days:
        conds.append("created BETWEEN :cr_lo AND :cr_hi")
        args["cr_lo"], args["cr_hi"] = now - days[1] * 86400, now - days[0] * 86400
    if keywords:
        marks = []
        for i, word in enumerate(keywords):
            args[f"k{i}"] = word.lower()
            marks.append(f"instr(lower(name), :k{i}) > 0")
        conds.append("(" + " OR ".join(marks) + ")")
    col = "g7" if sort == "growth_7d" else "g1"
    if sort in ("growth_1d", "growth_7d"):
        conds.append(f"{col} IS NOT NULL")
    if min_growth is not None:
        conds.append(f"{col} >= :mg")
        args["mg"] = float(min_growth)
    sql = (
        "WITH cur AS (SELECT uid, ccu, MAX(ts) AS ts FROM samples WHERE ts >= :cur GROUP BY uid), "
        "b1 AS (SELECT uid, ccu, MIN(ABS(ts - :t1)) AS gap FROM samples WHERE ts BETWEEN :t1lo AND :t1hi GROUP BY uid), "
        "b7 AS (SELECT uid, ccu, MIN(ABS(ts - :t7)) AS gap FROM samples WHERE ts BETWEEN :t7lo AND :t7hi GROUP BY uid) "
        "SELECT * FROM ("
        "SELECT w.uid AS uid, w.name AS name, w.place_id AS place_id, cur.ccu AS ccu, cur.ts AS ts, "
        "g.visits AS visits, g.created AS created, "
        "CASE WHEN b1.ccu >= :base THEN (cur.ccu - b1.ccu) * 100.0 / b1.ccu END AS g1, "
        "CASE WHEN b7.ccu >= :base THEN (cur.ccu - b7.ccu) * 100.0 / b7.ccu END AS g7 "
        "FROM cur JOIN watches w ON w.uid = cur.uid LEFT JOIN games g ON g.uid = cur.uid "
        "LEFT JOIN b1 ON b1.uid = cur.uid LEFT JOIN b7 ON b7.uid = cur.uid"
        f") WHERE {' AND '.join(conds)} ORDER BY {order}, ccu DESC LIMIT :limit"
    )
    rows = await asyncio.to_thread(_query_fresh, sql, args)
    if len(_rank_cache) >= RANK_CACHE_MAX:
        _rank_cache.clear()
    _rank_cache[cache_key] = (time.monotonic(), rows)
    return list(rows)


# ------------------------------------------------------------------ admin export (/admin-data-request)

EXPORT_GZ_ROWS = 50_000  # tables bigger than this are exported gzip-compressed
EXPORT_CHECK_EVERY = 2000  # rows between size checks while writing


def _csv_safe(value):
    """Spreadsheet programs run cells that look like formulas, and game names are written by strangers."""
    if isinstance(value, str) and value and (value[0] in "=@\t\r" or (value[0] in "+-" and any(c in value for c in "(|!"))):
        return "'" + value
    return value


def _write_table(cur, cols: list, base: str, gz: bool, max_bytes: int) -> list:
    """Writes one table as CSV (split into parts if a part would pass max_bytes). Returns the file paths."""
    import csv
    import gzip
    import io

    paths: list = []
    state: dict = {}

    def start():
        ext = ".csv.gz" if gz else ".csv"
        path = f"{base}.part{len(paths) + 1}{ext}"
        paths.append(path)
        raw = open(path, "wb")
        stream = gzip.GzipFile(fileobj=raw, mode="wb") if gz else raw
        text = io.TextIOWrapper(stream, encoding="utf-8", newline="")
        writer = csv.writer(text)
        writer.writerow(cols)
        state.update(raw=raw, stream=stream, text=text, writer=writer)

    def finish():
        state["text"].close()  # closes the gzip stream (writes its trailer) or the raw file
        state["raw"].close()

    def size_now() -> int:
        state["text"].flush()
        if gz:
            state["stream"].flush()
        return state["raw"].tell()

    start()
    n = 0
    for row in cur:
        state["writer"].writerow([_csv_safe(v) for v in row])
        n += 1
        if n % EXPORT_CHECK_EVERY == 0 and size_now() > max_bytes * 0.95:
            finish()
            start()
    finish()
    if len(paths) == 1:  # a single part needs no ".part1" in its name
        final = paths[0].replace(".part1", "", 1)
        os.replace(paths[0], final)
        paths = [final]
    return paths


def _export_all(directory: str, max_bytes: int) -> list:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    try:
        conn.execute("PRAGMA query_only=ON")
        names = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )]
        stamp = time.strftime("%Y%m%d-%H%M%S")
        out = []
        for name in names:
            total = conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
            cur = conn.execute(f'SELECT * FROM "{name}"')
            cols = [d[0] for d in cur.description]
            base = os.path.join(directory, f"{name}-{stamp}")
            out += _write_table(cur, cols, base, total > EXPORT_GZ_ROWS, max_bytes)
        return out
    finally:
        conn.close()


async def export_tables(directory: str, max_bytes: int) -> list:
    """Dumps EVERY table (submissions, samples = CCU graphs, watches, watchers, alarms, reminders, discord_waiting,
    claimed_games, dm_log, game_gcs, posted, never, discord_cache, games, meta...) into one CSV file each
    (gzip for big tables, split into parts that fit `max_bytes`). Returns the file paths."""
    await flush()  # write what is only in memory first
    return await asyncio.to_thread(_export_all, directory, max_bytes)


# ------------------------------------------------------------------ housekeeping


async def maintenance():
    now = int(time.time())
    for cache, ttl in ((_has, DISCORD_HAS_TTL), (_none, DISCORD_NONE_TTL)):
        for u in [u for u, v in cache.items() if now - (v[0] if isinstance(v, tuple) else v) >= ttl]:
            del cache[u]
    await transact(lambda c: [
        c.execute("DELETE FROM games WHERE seen < ?", (now - POOL_KEEP,)),
        c.execute("DELETE FROM samples WHERE ts < ?", (now - SAMPLE_KEEP,)),
        c.execute("DELETE FROM posted WHERE at < ?", (now - POSTED_KEEP,)),
        c.execute("DELETE FROM discord_cache WHERE (links IS NULL AND found_at < ?) OR found_at < ?",
                  (now - DISCORD_NONE_TTL, now - DISCORD_HAS_TTL)),
        c.execute("DELETE FROM never WHERE uid IN (SELECT uid FROM never ORDER BY at DESC LIMIT -1 OFFSET ?)", (NEVER_MAX,)),
        c.execute("DELETE FROM submissions WHERE channel_id IS NULL AND closed_at IS NULL AND submitted_at < ?",
                  (now - STALE_SUBMISSION,)),
        c.execute("DELETE FROM claimed_games WHERE message_id IS NULL AND claimed_at < ?", (now - STALE_SUBMISSION,)),
    ])
    await transact(lambda c: _prune_tracking(c, now))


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
