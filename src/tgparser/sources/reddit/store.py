"""The subreddit list, how far each one is read, the posts seen there and the
ones Reddit hides. Reddit's own state, on the core's connection.

The list is managed from the bot — /add r/x and /remove r/x — exactly like
Telegram's chat list, and for the same reason: which feeds are worth reading is
decided on the evidence in /stats, by whoever reads the orders, not by whoever
can ssh in and edit .env. Declared by `install()`, called once when the adapter
is built.
"""

import sqlite3

from ...core import store

SCHEMA = """
-- One row per subreddit being read. `added_at` doubles as the floor: a post
-- written before it was there before anybody asked for the subreddit, and is
-- not read as a new order.
CREATE TABLE IF NOT EXISTS reddit_subs (
    name     TEXT PRIMARY KEY,   -- lower case, no r/: the key is reddit:<name>
    added_at INTEGER NOT NULL
) WITHOUT ROWID;

-- How far each subreddit is read: every post written before `at` that the
-- archive had by then was handed over or turned away. Moved only by a read
-- that got to the end of what the archive has, or as far as its pages went;
-- a read that fails leaves it, and the next one reads that stretch again.
CREATE TABLE IF NOT EXISTS reddit_cursor (
    name TEXT PRIMARY KEY,
    at   INTEGER NOT NULL
) WITHOUT ROWID;

-- Posts that were read while Reddit hid them — removed, held by the spam
-- filter or AutoModerator, deleted — so that each is counted and journalled
-- once, and the ones a moderator may yet approve are looked up again once the
-- archive has read them a second time. `next_at` is when; NULL is never again.
-- Kept until the post is too old to be read as new.
CREATE TABLE IF NOT EXISTS reddit_held (
    id      TEXT PRIMARY KEY,    -- Reddit's id, base 36, no t3_
    name    TEXT NOT NULL,       -- the subreddit
    created INTEGER NOT NULL,
    why     TEXT NOT NULL,       -- removed_by_category, as the archive spells it
    next_at INTEGER
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS reddit_held_due ON reddit_held (next_at) WHERE next_at IS NOT NULL;

-- Posts a round could not read any more — a subreddit whose cursor was older
-- than REDDIT_MAX_AGE by the time it was read — written in the same
-- transaction that moves the cursor past them, and deleted once the admins
-- have been told. A round that crashes or is stopped before it alerts leaves
-- them here for the next one.
CREATE TABLE IF NOT EXISTS reddit_lost (
    name  TEXT NOT NULL,
    since INTEGER NOT NULL,
    until INTEGER NOT NULL
);

-- The mark of the reader before this one, which read Reddit's Atom feed: when
-- its last complete poll began. Only read, to start each subreddit's cursor
-- there the first time — what was written since went unread when the feed
-- went away.
CREATE TABLE IF NOT EXISTS reddit_read (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    at INTEGER NOT NULL
);

-- The listing poller's, from here on (poller.py): the reader that asks for a
-- subreddit's newest page rather than for what was written since a moment.

-- What it knows of each subreddit. No row: never read by it, so its first page
-- is only written down.
CREATE TABLE IF NOT EXISTS reddit_polls (
    name         TEXT PRIMARY KEY,
    polled_at    INTEGER,          -- when its last whole read began
    last_created INTEGER,          -- the newest post ever seen there
    since        INTEGER,          -- the oldest post of its first page: one
                                   -- written before it slid into the listing
                                   -- when others were deleted, and is not new
    next_at      INTEGER NOT NULL, -- when it is due
    span         INTEGER,          -- seconds a page of the listing covers
    busiest      REAL,             -- the same at its busiest hour of late,
                                   -- which is what it is read by
    misses       INTEGER NOT NULL DEFAULT 0,  -- "no such subreddit" in a row
    off_at       INTEGER           -- given up on after those; /add reads it again
) WITHOUT ROWID;

-- Every post seen on a page, by its id, which is all that tells a new post
-- from an old one: a moderator may let a post through hours after it was
-- written, and it takes its place in the listing by when it was written. Kept
-- for a week after it was last seen, not first: on a quiet subreddit the same
-- page stands for months.
CREATE TABLE IF NOT EXISTS reddit_seen (
    id       TEXT PRIMARY KEY,
    name     TEXT NOT NULL,
    first_at INTEGER NOT NULL,
    at       INTEGER NOT NULL,     -- last seen on a page
    lag      INTEGER               -- how old it was when first seen; NULL for
                                   -- one that was only written down
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS reddit_seen_at ON reddit_seen (at);
CREATE INDEX IF NOT EXISTS reddit_seen_lag ON reddit_seen (first_at) WHERE lag IS NOT NULL;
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
    """Off the list, with how far it was read and what it held: added again, it
    starts from its new `added_at`, not from a cursor days behind it."""
    db = store.conn()
    cur = db.execute("DELETE FROM reddit_subs WHERE name=?", (name,))
    db.execute("DELETE FROM reddit_cursor WHERE name=?", (name,))
    db.execute("DELETE FROM reddit_held WHERE name=?", (name,))
    db.execute("DELETE FROM reddit_polls WHERE name=?", (name,))
    db.execute("DELETE FROM reddit_seen WHERE name=?", (name,))
    db.commit()
    return cur.rowcount > 0


def subreddits() -> dict[str, int]:
    """{name: added_at}, oldest first."""
    rows = store.conn().execute("SELECT name, added_at FROM reddit_subs ORDER BY added_at, name")
    return {row["name"]: int(row["added_at"]) for row in rows}


def cursors() -> dict[str, int]:
    rows = store.conn().execute("SELECT name, at FROM reddit_cursor")
    return {row["name"]: int(row["at"]) for row in rows}


def move(name: str, at: int, *, back: bool = False,
         lost: tuple[int, int] | None = None) -> None:
    """A subreddit read up to `at`. Never backwards, unless `back` says the
    cursor there was wrong — written by a clock that was ahead. `lost` is the
    stretch the read could not reach any more, (since, until), kept to be
    alerted: the cursor never moves past a loss nobody will hear of.

    Nothing for a subreddit /remove took off the list while it was read."""
    db = store.conn()
    keep = "excluded.at" if back else "MAX(reddit_cursor.at, excluded.at)"
    # `WHERE` is what SQLite needs to tell the SELECT from the upsert after it.
    cur = db.execute("INSERT INTO reddit_cursor (name, at) SELECT ?, ?"
                     " WHERE EXISTS (SELECT 1 FROM reddit_subs WHERE name = ?)"
                     f" ON CONFLICT(name) DO UPDATE SET at = {keep}", (name, int(at), name))
    if lost and cur.rowcount:
        db.execute("INSERT INTO reddit_lost (name, since, until) VALUES (?,?,?)",
                   (name, int(lost[0]), int(lost[1])))
    db.commit()


def losses() -> list[sqlite3.Row]:
    """Losses not alerted yet, the oldest first."""
    return store.conn().execute(
        "SELECT rowid, name, since, until FROM reddit_lost ORDER BY since, name").fetchall()


def told(rowids: list[int]) -> None:
    """Losses the admins have been told of."""
    db = store.conn()
    db.executemany("DELETE FROM reddit_lost WHERE rowid = ?", [(r,) for r in rowids])
    db.commit()


def covered() -> int | None:
    """The Atom reader's mark: when its last complete poll began, or None."""
    row = store.conn().execute("SELECT at FROM reddit_read WHERE id = 1").fetchone()
    return int(row["at"]) if row else None


def hold(post_id: str, name: str, created: int, why: str, next_at: int | None) -> bool:
    """A hidden post, the first time it is read. False when it was read before,
    or its subreddit is no longer on the list."""
    db = store.conn()
    cur = db.execute("INSERT OR IGNORE INTO reddit_held (id, name, created, why, next_at)"
                     " SELECT ?,?,?,?,? WHERE EXISTS (SELECT 1 FROM reddit_subs WHERE name = ?)",
                     (post_id, name, created, why, next_at, name))
    db.commit()
    return cur.rowcount > 0


def due(at: int, limit: int) -> list[sqlite3.Row]:
    """Hidden posts to look up again by `at`, the longest waiting first."""
    return store.conn().execute(
        "SELECT id, name, created, why, next_at FROM reddit_held"
        " WHERE next_at IS NOT NULL AND next_at <= ? ORDER BY next_at LIMIT ?",
        (at, limit)).fetchall()


def later(post_id: str, next_at: int | None) -> None:
    """When to look a hidden post up again; None for never."""
    db = store.conn()
    db.execute("UPDATE reddit_held SET next_at = ? WHERE id = ?", (next_at, post_id))
    db.commit()


def waiting() -> int:
    """Hidden posts that will be looked up again."""
    row = store.conn().execute(
        "SELECT COUNT(*) n FROM reddit_held WHERE next_at IS NOT NULL").fetchone()
    return int(row["n"])


def forget(before: int) -> None:
    """Hidden posts written before `before`: too old to be read as new now."""
    db = store.conn()
    db.execute("DELETE FROM reddit_held WHERE created < ?", (before,))
    db.commit()


# --- the listing poller's ------------------------------------------------------

def polls() -> dict[str, sqlite3.Row]:
    """{name: what is known of it}, of the subreddits read at least once or
    asked for in vain."""
    return {row["name"]: row for row in store.conn().execute("SELECT * FROM reddit_polls")}


def known(ids: list[str]) -> set[str]:
    """Which of these posts were seen before."""
    marks = ",".join("?" * len(ids))
    return {row["id"] for row in store.conn().execute(
        f"SELECT id FROM reddit_seen WHERE id IN ({marks})", ids)}


def read(name: str, *, at: int, next_at: int, posts: list[tuple[str, int | None]],
         newest: int | None, span: int | None, busiest: float | None = None,
         since: int | None = None,
         lost: tuple[int, int] | None = None) -> bool:
    """A subreddit read to the end of what is new there, all of it in one
    transaction: the posts seen, (id, how old it was or None), how far it is
    read, when it is due again and the stretch the read could not reach. A
    restart in the middle finds either none of it, and reads the page again,
    or the whole.

    `since` is given by the first read only. False, and nothing written, for a
    subreddit /remove took off the list while it was read."""
    db = store.conn()
    if not db.execute("SELECT 1 FROM reddit_subs WHERE name = ?", (name,)).fetchone():
        return False
    try:
        db.executemany(
            "INSERT INTO reddit_seen (id, name, first_at, at, lag) VALUES (?,?,?,?,?)"
            " ON CONFLICT(id) DO UPDATE SET at = excluded.at",
            [(post_id, name, at, at, lag) for post_id, lag in posts])
        db.execute(
            "INSERT INTO reddit_polls (name, polled_at, last_created, since, next_at, span,"
            " busiest) VALUES (?,?,?,?,?,?,?) ON CONFLICT(name) DO UPDATE SET"
            " polled_at = excluded.polled_at, next_at = excluded.next_at,"
            " last_created = NULLIF(MAX(COALESCE(last_created, 0),"
            " COALESCE(excluded.last_created, 0)), 0),"
            " since = COALESCE(excluded.since, since), span = COALESCE(excluded.span, span),"
            " busiest = COALESCE(excluded.busiest, busiest), misses = 0, off_at = NULL",
            (name, at, newest, since, next_at, span, busiest))
        # The archive reader's cursor too: how far the subreddit is read, for
        # /status, and where that reader goes on from if it is switched back.
        db.execute("INSERT INTO reddit_cursor (name, at) VALUES (?,?)"
                   " ON CONFLICT(name) DO UPDATE SET at = excluded.at", (name, at))
        if lost:
            db.execute("INSERT INTO reddit_lost (name, since, until) VALUES (?,?,?)",
                       (name, int(lost[0]), int(lost[1])))
    except BaseException:
        db.rollback()
        raise
    db.commit()
    return True


def again(name: str, next_at: int) -> None:
    """When to ask again after a read that failed. Nothing else moves."""
    db = store.conn()
    db.execute("INSERT INTO reddit_polls (name, next_at) SELECT ?, ?"
               " WHERE EXISTS (SELECT 1 FROM reddit_subs WHERE name = ?)"
               " ON CONFLICT(name) DO UPDATE SET next_at = excluded.next_at",
               (name, next_at, name))
    db.commit()


def missed(name: str, next_at: int, limit: int) -> bool:
    """One more "no such subreddit" in a row. True when it was the `limit`-th
    and the subreddit is not read any more."""
    again(name, next_at)
    db = store.conn()
    db.execute("UPDATE reddit_polls SET misses = misses + 1 WHERE name = ?", (name,))
    cur = db.execute("UPDATE reddit_polls SET off_at = ? WHERE name = ? AND misses >= ?"
                     " AND off_at IS NULL", (store.now(), name, limit))
    db.commit()
    return cur.rowcount > 0


def lags(since: int) -> list[int]:
    """How old each post first seen since then was, the freshest first."""
    return [int(row["lag"]) for row in store.conn().execute(
        "SELECT lag FROM reddit_seen WHERE lag IS NOT NULL AND first_at >= ? ORDER BY lag",
        (since,))]


def prune(before: int) -> None:
    """Posts not seen on a page since `before`."""
    db = store.conn()
    db.execute("DELETE FROM reddit_seen WHERE at < ?", (before,))
    db.commit()
