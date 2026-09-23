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
