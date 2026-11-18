"""What the job boards source remembers across a restart, on the core's
connection.

Which listings each board has shown, for as long as it keeps showing them. A
board answers with its latest N listings every time and keeps one up for a
month or more, while the claim ledger forgets a post after a week
(store.CLAIM_KEEP): without a ledger of its own, every listing still up a week
later would be read as new again. A row is renewed at every read the listing is
in, and goes a month after the board stopped showing it.

And when each board last showed a listing new to it, so that a board gone quiet
is alerted once per quiet spell, not after every deploy.

Declared by `install()`, called once when the adapter is built.
"""

from collections.abc import Iterable

from ...core import store

# How long a listing is remembered after the board last showed it. Longer than
# any board keeps one off its feed and then brings it back.
FORGET_AFTER = 30 * 86400

SCHEMA = """
-- One row per listing a board has shown. Renewed while it is up.
CREATE TABLE IF NOT EXISTS board_seen (
    board      TEXT NOT NULL,      -- a key from sources/boards/boards.py
    item       TEXT NOT NULL,      -- the board's id for the listing
    first_seen INTEGER NOT NULL,   -- epoch seconds
    last_seen  INTEGER NOT NULL,   -- the last read it was in
    PRIMARY KEY (board, item)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS board_seen_last ON board_seen(last_seen);

-- One row per board: when it last showed a listing new to it, and whether the
-- quiet spell since then has been alerted.
CREATE TABLE IF NOT EXISTS board_state (
    board    TEXT PRIMARY KEY,
    last_new INTEGER NOT NULL,
    alerted  INTEGER NOT NULL DEFAULT 0
) WITHOUT ROWID;
"""


def install() -> None:
    store.apply_schema(SCHEMA)


def started(board: str) -> bool:
    """Whether this board has been read before: its first read meets everything
    it already lists, and a listing with no date among them is not new."""
    row = store.conn().execute(
        "SELECT 1 FROM board_seen WHERE board = ? LIMIT 1", (board,)).fetchone()
    return row is not None


def known(board: str, items: Iterable[str]) -> set[str]:
    """Which of these listings the board has shown before."""
    wanted = list(dict.fromkeys(items))
    found: set[str] = set()
    db = store.conn()
    # Under SQLite's limit on bound parameters, however long the feed.
    for start in range(0, len(wanted), 500):
        chunk = wanted[start:start + 500]
        marks = ",".join("?" * len(chunk))
        found.update(row["item"] for row in db.execute(
            f"SELECT item FROM board_seen WHERE board = ? AND item IN ({marks})",
            (board, *chunk)))
    return found


def remember(board: str, items: Iterable[str], at: int) -> None:
    """These listings are in the board's answer at `at`: new ones are written,
    the rest renewed."""
    db = store.conn()
    db.executemany(
        "INSERT INTO board_seen (board, item, first_seen, last_seen) VALUES (?,?,?,?)"
        " ON CONFLICT(board, item) DO UPDATE SET last_seen = excluded.last_seen",
        [(board, item, at, at) for item in dict.fromkeys(items)],
    )
    db.commit()


def forget(before: int) -> int:
    """Listings no board has shown since `before`. How many went."""
    db = store.conn()
    cur = db.execute("DELETE FROM board_seen WHERE last_seen < ?", (before,))
    db.commit()
    return cur.rowcount


def last_new(board: str) -> int | None:
    """When the board last showed a listing new to it; None before its first read."""
    row = store.conn().execute(
        "SELECT last_new FROM board_state WHERE board = ?", (board,)).fetchone()
    return None if row is None else int(row["last_new"])


def renew(board: str, at: int) -> None:
    """The board showed something new at `at`, or was read for the first time:
    the quiet spell, if there was one, is over."""
    db = store.conn()
    db.execute(
        "INSERT INTO board_state (board, last_new, alerted) VALUES (?,?,0)"
        " ON CONFLICT(board) DO UPDATE SET last_new = excluded.last_new, alerted = 0",
        (board, at),
    )
    db.commit()


def first_quiet(board: str) -> bool:
    """True the first time this quiet spell is reported. Atomic."""
    db = store.conn()
    cur = db.execute(
        "UPDATE board_state SET alerted = 1 WHERE board = ? AND alerted = 0", (board,))
    db.commit()
    return cur.rowcount > 0
