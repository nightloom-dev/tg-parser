"""The subreddit list. Reddit's own state, on the core's connection.

Managed from the bot — /add r/x and /remove r/x — exactly like Telegram's chat
list, and for the same reason: which feeds are worth reading is decided on the
evidence in /stats, by whoever reads the orders, not by whoever can ssh in and
edit .env. Declared by `install()`, called once when the adapter is built.
"""

from ...core import store

SCHEMA = """
-- One row per subreddit being read. `added_at` doubles as the floor: a post
-- written before it was there before anybody asked for the subreddit, and a
-- quiet one's listing reaches months back, so it is not replayed as new orders.
CREATE TABLE IF NOT EXISTS reddit_subs (
    name     TEXT PRIMARY KEY,   -- lower case, no r/: the key is reddit:<name>
    added_at INTEGER NOT NULL
) WITHOUT ROWID;

-- How far the listing is known to be read: when the last poll that turned
-- pages down to entries it had already covered began. One row. A poll that
-- fails half-way leaves it where it was, so the next one reads that stretch
-- again; in the database, so a restart in the middle of one does too.
CREATE TABLE IF NOT EXISTS reddit_read (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    at INTEGER NOT NULL
);
"""


def install() -> None:
    store.apply_schema(SCHEMA)


def add(name: str, at: int | None = None) -> bool:
    """True when the subreddit was not on the list yet."""
    db = store.conn()
    cur = db.execute(
        "INSERT OR IGNORE INTO reddit_subs (name, added_at) VALUES (?,?)",
        (name, store.now() if at is None else at),
    )
    db.commit()
    return cur.rowcount > 0


def remove(name: str) -> bool:
    db = store.conn()
    cur = db.execute("DELETE FROM reddit_subs WHERE name=?", (name,))
    db.commit()
    return cur.rowcount > 0


def subreddits() -> dict[str, int]:
    """{name: added_at}, oldest first — the order they go into the URL in."""
    rows = store.conn().execute("SELECT name, added_at FROM reddit_subs ORDER BY added_at, name")
    return {row["name"]: int(row["added_at"]) for row in rows}


def covered() -> int | None:
    """When the last complete poll began, or None before the first one."""
    row = store.conn().execute("SELECT at FROM reddit_read WHERE id = 1").fetchone()
    return int(row["at"]) if row else None


def seed(at: int) -> int:
    """The mark of a database that has none, set and returned: the last claim a
    Reddit poll made — a version that read one page a poll had read that far —
    or `at` when there is none."""
    db = store.conn()
    db.execute(
        "INSERT OR IGNORE INTO reddit_read (id, at)"
        " SELECT 1, COALESCE(MAX(at), ?) FROM seen WHERE source LIKE 'reddit:%'",
        (at,),
    )
    db.commit()
    return covered() or at


def cover(at: int) -> None:
    db = store.conn()
    db.execute("INSERT INTO reddit_read (id, at) VALUES (1, ?)"
               " ON CONFLICT(id) DO UPDATE SET at = excluded.at", (at,))
    db.commit()
