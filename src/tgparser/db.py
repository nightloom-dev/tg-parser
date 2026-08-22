"""SQLite persistence. Single connection, WAL, stdlib only.

Every write is a handful of microseconds at this volume, so it runs inline on
the event loop instead of behind aiosqlite.
"""

import json
import sqlite3
import time

from .config import cfg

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

-- Exact claim ledger. A watermark alone loses messages when a live event and a
-- history sweep overlap, so each message id is claimed individually.
CREATE TABLE IF NOT EXISTS seen (
    tg_id   INTEGER NOT NULL,
    msg_id  INTEGER NOT NULL,
    at      INTEGER NOT NULL,
    PRIMARY KEY (tg_id, msg_id)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS subscribers (
    user_id INTEGER PRIMARY KEY,
    added_at INTEGER NOT NULL
);

-- Group topics the bot posts into. thread_id 0 means "the group itself".
CREATE TABLE IF NOT EXISTS targets (
    chat_id   INTEGER NOT NULL,
    thread_id INTEGER NOT NULL DEFAULT 0,
    title     TEXT,
    added_at  INTEGER NOT NULL,
    PRIMARY KEY (chat_id, thread_id)
);

CREATE TABLE IF NOT EXISTS orders (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    norm      TEXT NOT NULL,          -- normalised text used for fuzzy dedup
    payload   TEXT NOT NULL,          -- json: parsed fields
    links     TEXT NOT NULL,          -- json: list of source links
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS orders_recent ON orders (created_at);

-- Where each order was posted, so a later repost can edit instead of re-send.
CREATE TABLE IF NOT EXISTS deliveries (
    order_id   INTEGER NOT NULL,
    chat_id    INTEGER NOT NULL,
    thread_id  INTEGER NOT NULL DEFAULT 0,
    message_id INTEGER NOT NULL,
    PRIMARY KEY (order_id, chat_id, thread_id)
);
"""

_db: sqlite3.Connection


def connect() -> sqlite3.Connection:
    global _db
    _db = sqlite3.connect(cfg.db_path, check_same_thread=False)
    _db.row_factory = sqlite3.Row
    _db.execute("PRAGMA journal_mode=WAL")
    _db.execute("PRAGMA synchronous=NORMAL")
    _db.executescript(SCHEMA)
    # CREATE TABLE IF NOT EXISTS never adds a column to a table that already
    # exists, so new columns need saying out loud.
    columns = {r["name"] for r in _db.execute("PRAGMA table_info(sources)")}
    if "access_hash" not in columns:
        _db.execute("ALTER TABLE sources ADD COLUMN access_hash INTEGER")
    _db.commit()
    return _db


def now() -> int:
    return int(time.time())


# --- sources -----------------------------------------------------------------

def add_source(
    tg_id: int, title: str, username: str | None, mode: str, access_hash: int | None = None
) -> bool:
    cur = _db.execute(
        "INSERT OR IGNORE INTO sources (tg_id, title, username, mode, added_at, access_hash)"
        " VALUES (?,?,?,?,?,?)",
        (tg_id, title, username, mode, now(), access_hash),
    )
    _db.commit()
    return cur.rowcount > 0


def set_access_hash(tg_id: int, access_hash: int) -> None:
    """Backfill for rows added before the hash was stored."""
    _db.execute("UPDATE sources SET access_hash=? WHERE tg_id=?", (access_hash, tg_id))
    _db.commit()


def remove_source(tg_id: int) -> bool:
    cur = _db.execute("DELETE FROM sources WHERE tg_id=?", (tg_id,))
    _db.commit()
    return cur.rowcount > 0


def list_sources() -> list[sqlite3.Row]:
    return _db.execute("SELECT * FROM sources ORDER BY title").fetchall()


def joins_today() -> int:
    row = _db.execute(
        "SELECT COUNT(*) c FROM sources WHERE mode='live' AND added_at > ?", (now() - 86400,)
    ).fetchone()
    return int(row["c"])


def set_cursor(tg_id: int, msg_id: int) -> None:
    _db.execute("UPDATE sources SET cursor=? WHERE tg_id=? AND cursor<?", (msg_id, tg_id, msg_id))
    _db.commit()


def claim(tg_id: int, msg_id: int) -> bool:
    """True if this message has not been processed before. Atomic."""
    cur = _db.execute(
        "INSERT OR IGNORE INTO seen (tg_id, msg_id, at) VALUES (?,?,?)", (tg_id, msg_id, now())
    )
    _db.commit()
    return cur.rowcount > 0


def prune_seen(max_age: int = 7 * 86400) -> None:
    _db.execute("DELETE FROM seen WHERE at < ?", (now() - max_age,))
    _db.execute("DELETE FROM orders WHERE created_at < ?", (now() - max_age,))
    _db.execute("DELETE FROM deliveries WHERE order_id NOT IN (SELECT id FROM orders)")
    _db.commit()


# --- delivery targets --------------------------------------------------------

def add_subscriber(user_id: int) -> None:
    _db.execute("INSERT OR IGNORE INTO subscribers VALUES (?,?)", (user_id, now()))
    _db.commit()


def remove_subscriber(user_id: int) -> None:
    _db.execute("DELETE FROM subscribers WHERE user_id=?", (user_id,))
    _db.commit()


def list_subscribers() -> list[int]:
    return [r["user_id"] for r in _db.execute("SELECT user_id FROM subscribers")]


def add_target(chat_id: int, thread_id: int, title: str | None) -> bool:
    cur = _db.execute(
        "INSERT OR IGNORE INTO targets (chat_id, thread_id, title, added_at) VALUES (?,?,?,?)",
        (chat_id, thread_id, title, now()),
    )
    _db.commit()
    return cur.rowcount > 0


def remove_target(chat_id: int, thread_id: int) -> bool:
    cur = _db.execute("DELETE FROM targets WHERE chat_id=? AND thread_id=?", (chat_id, thread_id))
    _db.commit()
    return cur.rowcount > 0


def list_targets() -> list[sqlite3.Row]:
    return _db.execute("SELECT * FROM targets").fetchall()


# --- orders ------------------------------------------------------------------

def recent_orders(window: int) -> list[sqlite3.Row]:
    return _db.execute(
        "SELECT id, norm, links FROM orders WHERE created_at > ? ORDER BY id DESC",
        (now() - window,),
    ).fetchall()


def insert_order(norm: str, payload: dict, links: list[str]) -> int:
    cur = _db.execute(
        "INSERT INTO orders (norm, payload, links, created_at) VALUES (?,?,?,?)",
        (norm, json.dumps(payload, ensure_ascii=False), json.dumps(links), now()),
    )
    _db.commit()
    return int(cur.lastrowid)


def get_order(order_id: int) -> sqlite3.Row | None:
    return _db.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()


def append_link(order_id: int, link: str) -> list[str] | None:
    """Add a repost link to an existing order. None if it was already there."""
    row = get_order(order_id)
    if row is None:
        return None
    links = json.loads(row["links"])
    if link in links:
        return None
    links.append(link)
    _db.execute("UPDATE orders SET links=? WHERE id=?", (json.dumps(links), order_id))
    _db.commit()
    return links


def record_delivery(order_id: int, chat_id: int, thread_id: int, message_id: int) -> None:
    _db.execute(
        "INSERT OR REPLACE INTO deliveries VALUES (?,?,?,?)",
        (order_id, chat_id, thread_id, message_id),
    )
    _db.commit()


def list_deliveries(order_id: int) -> list[sqlite3.Row]:
    return _db.execute("SELECT * FROM deliveries WHERE order_id=?", (order_id,)).fetchall()
