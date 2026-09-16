"""SQLite persistence. Single connection, WAL, stdlib only.

Every write is a handful of microseconds at this volume, so it runs inline on
the event loop instead of behind aiosqlite.
"""

import json
import sqlite3
import time
from datetime import datetime, timedelta

from . import config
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
    created_at INTEGER NOT NULL,
    -- Hash of the message as posted. A deleted-and-reposted message is the same
    -- words under a new id, so this catches it exactly, before the fuzzy scan
    -- and before either model is billed again.
    text_hash TEXT,
    -- Normalised client handle. Two orders naming the same client are held to a
    -- lower similarity bar — that is the repost people actually make.
    client    TEXT
);

-- Where each order was posted, so a later repost can edit instead of re-send.
CREATE TABLE IF NOT EXISTS deliveries (
    order_id   INTEGER NOT NULL,
    chat_id    INTEGER NOT NULL,
    thread_id  INTEGER NOT NULL DEFAULT 0,
    message_id INTEGER NOT NULL,
    PRIMARY KEY (order_id, chat_id, thread_id)
);

-- Per-chat, per-day counters. Long format (one row per metric) so a new metric
-- never needs an ALTER TABLE. Deliberately outside prune_seen: a few rows a day
-- is nothing, and the whole point is comparing sources over time.
CREATE TABLE IF NOT EXISTS stats (
    day    TEXT NOT NULL,       -- 'YYYY-MM-DD' in RECAP_TZ
    tg_id  INTEGER NOT NULL,    -- 0 for process-wide bookkeeping
    kind   TEXT NOT NULL,       -- seen | cheap | passed | smart | orders | maybe
                                -- | replies | dupes | dropped | rej:<reason>
    n      INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (day, tg_id, kind)
) WITHOUT ROWID;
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
    for table, column, decl in (
        ("sources", "access_hash", "INTEGER"),
        ("orders", "text_hash", "TEXT"),
        ("orders", "client", "TEXT"),
    ):
        if column not in {r["name"] for r in _db.execute(f"PRAGMA table_info({table})")}:
            _db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
    # After the migration, not in SCHEMA: an index cannot be declared on a column
    # an already-existing table has only just grown.
    _db.execute("CREATE INDEX IF NOT EXISTS orders_recent ON orders (created_at)")
    _db.execute("CREATE INDEX IF NOT EXISTS orders_hash ON orders (text_hash)")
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
    # Orders have to outlive the dedup window, or a repost that lands just
    # inside it would find nothing left to collapse into.
    _db.execute(
        "DELETE FROM orders WHERE created_at < ?", (now() - max(max_age, cfg.dedup_window),)
    )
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

def recent_orders(window: int, limit: int = 600) -> list[sqlite3.Row]:
    """Dedup candidates, newest first — the most likely match is the most recent."""
    return _db.execute(
        "SELECT id, norm, client FROM orders WHERE created_at > ? ORDER BY id DESC LIMIT ?",
        (now() - window, limit),
    ).fetchall()


def order_by_hash(text_hash: str, window: int) -> int | None:
    """The order this exact message already produced, if it is still in window."""
    if not text_hash:
        return None
    row = _db.execute(
        "SELECT id FROM orders WHERE text_hash=? AND created_at > ? ORDER BY id DESC LIMIT 1",
        (text_hash, now() - window),
    ).fetchone()
    return int(row["id"]) if row else None


def insert_order(
    norm: str, payload: dict, links: list[str], text_hash: str = "", client: str | None = None
) -> int:
    cur = _db.execute(
        "INSERT INTO orders (norm, payload, links, created_at, text_hash, client)"
        " VALUES (?,?,?,?,?,?)",
        (norm, json.dumps(payload, ensure_ascii=False), json.dumps(links), now(),
         text_hash or None, client),
    )
    _db.commit()
    return int(cur.lastrowid)


def update_payload(order_id: int, payload: dict) -> None:
    """Rewrite the parsed fields of an order — used when a draft reply lands."""
    _db.execute(
        "UPDATE orders SET payload=? WHERE id=?",
        (json.dumps(payload, ensure_ascii=False), order_id),
    )
    _db.commit()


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


# --- stats -------------------------------------------------------------------

def day(offset: int = 0) -> str:
    """Bucket key. offset=-1 is yesterday, in the configured timezone."""
    return (datetime.now(config.tz()) + timedelta(days=offset)).strftime("%Y-%m-%d")


def bump(tg_id: int, kind: str, n: int = 1) -> None:
    _db.execute(
        "INSERT INTO stats (day, tg_id, kind, n) VALUES (?,?,?,?)"
        " ON CONFLICT(day, tg_id, kind) DO UPDATE SET n = n + excluded.n",
        (day(), tg_id, kind, n),
    )
    _db.commit()


def bump_many(kind: str, counts: dict[int, int]) -> None:
    """One statement for a whole batch, which spans many chats at once."""
    if not counts:
        return
    today = day()
    _db.executemany(
        "INSERT INTO stats (day, tg_id, kind, n) VALUES (?,?,?,?)"
        " ON CONFLICT(day, tg_id, kind) DO UPDATE SET n = n + excluded.n",
        [(today, tg_id, kind, n) for tg_id, n in counts.items()],
    )
    _db.commit()


def stats_between(first_day: str, last_day: str) -> dict[int, dict[str, int]]:
    """{tg_id: {kind: n}} over an inclusive day range. tg_id 0 is excluded —
    it holds process bookkeeping, not chat traffic."""
    out: dict[int, dict[str, int]] = {}
    rows = _db.execute(
        "SELECT tg_id, kind, SUM(n) n FROM stats"
        " WHERE day BETWEEN ? AND ? AND tg_id != 0 GROUP BY tg_id, kind",
        (first_day, last_day),
    )
    for row in rows:
        out.setdefault(row["tg_id"], {})[row["kind"]] = int(row["n"])
    return out


def order_payloads(first_day: str, last_day: str) -> list[dict]:
    """Parsed orders created within an inclusive day range. Note that orders
    older than prune_seen's window are gone, so long ranges under-report."""
    start = datetime.strptime(first_day, "%Y-%m-%d").replace(tzinfo=config.tz())
    end = datetime.strptime(last_day, "%Y-%m-%d").replace(tzinfo=config.tz()) + timedelta(days=1)
    rows = _db.execute(
        "SELECT payload FROM orders WHERE created_at >= ? AND created_at < ?",
        (int(start.timestamp()), int(end.timestamp())),
    )
    return [json.loads(r["payload"]) for r in rows]


def source_titles() -> dict[int, str]:
    return {s["tg_id"]: s["title"] for s in list_sources()}


def claim_recap(recap_day: str) -> bool:
    """True if this day's recap has not been sent yet. Atomic, so a restart
    inside the recap hour cannot send it twice."""
    cur = _db.execute(
        "INSERT OR IGNORE INTO stats (day, tg_id, kind, n) VALUES (?,0,'recap',1)", (recap_day,)
    )
    _db.commit()
    return cur.rowcount > 0
