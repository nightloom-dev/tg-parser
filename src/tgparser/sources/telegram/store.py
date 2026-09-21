"""The monitored-chat list. Telegram's own state, on the core's connection.

Everything in here is MTProto-shaped — peer ids, access hashes, history
cursors — which is exactly why it is not in core.store. The table and its
migration are declared by `install()`, called once when the adapter is built.
"""

import sqlite3

from ...core import store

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
    access_hash INTEGER
);
"""


def install() -> None:
    store.apply_schema(SCHEMA)
    # CREATE TABLE IF NOT EXISTS never adds a column to a table that already
    # exists, so a database from before the hash was stored needs saying out loud.
    db = store.conn()
    columns = {r["name"] for r in db.execute("PRAGMA table_info(sources)")}
    if "access_hash" not in columns:
        db.execute("ALTER TABLE sources ADD COLUMN access_hash INTEGER")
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


def joins_today() -> int:
    row = store.conn().execute(
        "SELECT COUNT(*) c FROM sources WHERE mode='live' AND added_at > ?",
        (store.now() - 86400,),
    ).fetchone()
    return int(row["c"])


def set_cursor(tg_id: int, msg_id: int) -> None:
    db = store.conn()
    db.execute("UPDATE sources SET cursor=? WHERE tg_id=? AND cursor<?", (msg_id, tg_id, msg_id))
    db.commit()
