"""The monitored-chat list. Telegram's own state, on the core's connection.

Everything in here is MTProto-shaped — peer ids, access hashes, history
cursors — which is exactly why it is not in core.store. The table and its
migration are declared by `install()`, called once when the adapter is built.
"""

import logging
import sqlite3

from ...core import store

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS sources (
    tg_id       INTEGER PRIMARY KEY,
    title       TEXT NOT NULL,
    username    TEXT,
    mode        TEXT NOT NULL DEFAULT 'poll',   -- 'live' (joined) | 'poll' (public history)
    cursor      INTEGER NOT NULL DEFAULT 0,     -- highest message id fetched
    added_at    INTEGER NOT NULL,
    -- Telethon can only turn a bare id into an InputPeer through its session
    -- entity cache, and StringSession is read from env and never written back,
    -- so that cache is empty after every restart. Keeping the hash here makes
    -- this table self-sufficient. NULL only for rows written before this column.
    access_hash INTEGER,
    -- A chat that kicked or banned the account fails every read for good,
    -- and was a log line a round and nothing else. Reads failed in a row, the
    -- last one's error class, since when, and whether the admins were told.
    fails         INTEGER NOT NULL DEFAULT 0,
    error         TEXT,
    failing_since INTEGER,
    alerted       INTEGER NOT NULL DEFAULT 0
);

-- Every join the account asked Telegram for, written before it is sent: what
-- the quota of joins a day counts. Counted from the list instead, a chat
-- removed again gave its join back and a join whose read then failed was
-- never counted, though both were joins to Telegram. Never deleted by /remove.
CREATE TABLE IF NOT EXISTS tg_joins (
    at    INTEGER NOT NULL,
    title TEXT NOT NULL
);
"""

# The columns added after the table first shipped, as ALTER TABLE declares them.
_ADDED = {
    "access_hash": "INTEGER",
    "fails": "INTEGER NOT NULL DEFAULT 0",
    "error": "TEXT",
    "failing_since": "INTEGER",
    "alerted": "INTEGER NOT NULL DEFAULT 0",
}


def install(quota: int = 0) -> None:
    """The tables, and what a database from before them needs. `quota` is
    the joins a day the ledger is held to (MAX_JOINS_PER_DAY)."""
    db = store.conn()
    tables = {r["name"] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    store.apply_schema(SCHEMA)
    if "sources" in tables and "tg_joins" not in tables:
        # The ledger starts on a database that had a chat list: which joins
        # the last day made is not on record, since the list kept only the
        # chats still on it. Started empty, the day around the upgrade
        # allowed the quota twice; counted as spent, it allows none for a day.
        db.executemany("INSERT INTO tg_joins (at, title) VALUES (?,?)",
                       [(store.now(), "joins before the ledger")] * quota)
        log.warning("joins ledger started: today's quota of %d counted as used, no join"
                    " for 24 hours", quota)
    # CREATE TABLE IF NOT EXISTS never adds a column to a table that already
    # exists, so a database from before one was added needs saying out loud.
    columns = {r["name"] for r in db.execute("PRAGMA table_info(sources)")}
    for name, declared in _ADDED.items():
        if name not in columns:
            db.execute(f"ALTER TABLE sources ADD COLUMN {name} {declared}")
    db.commit()


def add_source(
    tg_id: int, title: str, username: str | None, mode: str, access_hash: int | None = None
) -> bool:
    db = store.conn()
    cur = db.execute(
        "INSERT OR IGNORE INTO sources (tg_id, title, username, mode, added_at, access_hash)"
        " VALUES (?,?,?,?,?,?)",
        (tg_id, title, username, mode, store.now(), access_hash),
    )
    db.commit()
    return cur.rowcount > 0


def set_access_hash(tg_id: int, access_hash: int) -> None:
    """Backfill for rows added before the hash was stored."""
    db = store.conn()
    db.execute("UPDATE sources SET access_hash=? WHERE tg_id=?", (access_hash, tg_id))
    db.commit()


def remove_source(tg_id: int) -> bool:
    db = store.conn()
    cur = db.execute("DELETE FROM sources WHERE tg_id=?", (tg_id,))
    db.commit()
    return cur.rowcount > 0


def list_sources() -> list[sqlite3.Row]:
    return store.conn().execute("SELECT * FROM sources ORDER BY title").fetchall()


def joined(title: str) -> None:
    """A join about to be asked for, whatever comes of it."""
    db = store.conn()
    db.execute("INSERT INTO tg_joins (at, title) VALUES (?,?)", (store.now(), title))
    db.commit()


def joins_today() -> int:
    """Joins asked for in the last 24 hours."""
    row = store.conn().execute(
        "SELECT COUNT(*) c FROM tg_joins WHERE at > ?", (store.now() - 86400,)
    ).fetchone()
    return int(row["c"])


def set_cursor(tg_id: int, msg_id: int) -> None:
    db = store.conn()
    db.execute("UPDATE sources SET cursor=? WHERE tg_id=? AND cursor<?", (msg_id, tg_id, msg_id))
    db.commit()


def read_failed(tg_id: int, error: str) -> sqlite3.Row | None:
    """One more failed read of a chat; its row as it stands after it."""
    db = store.conn()
    db.execute(
        "UPDATE sources SET fails = fails + 1, error = ?,"
        " failing_since = COALESCE(failing_since, ?) WHERE tg_id = ?",
        (error, store.now(), tg_id),
    )
    db.commit()
    return db.execute("SELECT * FROM sources WHERE tg_id=?", (tg_id,)).fetchone()


def read_ok(tg_id: int) -> sqlite3.Row | None:
    """A clean read: the chat's run of failures, if it had one, is over.
    Its row as it was before, or None when it had not failed."""
    db = store.conn()
    row = db.execute("SELECT * FROM sources WHERE tg_id=? AND fails>0", (tg_id,)).fetchone()
    if row is not None:
        db.execute(
            "UPDATE sources SET fails=0, error=NULL, failing_since=NULL, alerted=0"
            " WHERE tg_id=?", (tg_id,),
        )
        db.commit()
    return row


def failing(at_least: int) -> list[sqlite3.Row]:
    """The chats whose last `at_least` reads or more all failed."""
    return store.conn().execute(
        "SELECT * FROM sources WHERE fails >= ? ORDER BY title", (at_least,)
    ).fetchall()


def mark_alerted(tg_ids: list[int]) -> None:
    db = store.conn()
    db.executemany("UPDATE sources SET alerted=1 WHERE tg_id=?", [(i,) for i in tg_ids])
    db.commit()


def move_source(old_id: int, new_id: int, access_hash: int | None, cursor: int = 0) -> None:
    """A basic group that became a supergroup goes on under the supergroup's
    id, read from its start — its message ids begin again at one — or from
    `cursor`. When the supergroup was on the list already, the old row is
    only dropped."""
    db = store.conn()
    db.execute(
        "UPDATE OR IGNORE sources SET tg_id=?, access_hash=?, cursor=?, fails=0,"
        " error=NULL, failing_since=NULL, alerted=0 WHERE tg_id=?",
        (new_id, access_hash, cursor, old_id),
    )
    db.execute("DELETE FROM sources WHERE tg_id=?", (old_id,))
    db.commit()
