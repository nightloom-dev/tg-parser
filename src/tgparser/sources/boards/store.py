"""What the job boards source remembers across a restart, on the core's
connection.

Which listings each board has shown, for as long as it keeps showing them. A
board answers with its latest N listings every time and keeps one up for a
month or more, while the claim ledger forgets a post after a week
(store.CLAIM_KEEP): without a ledger of its own, every listing still up a week
later would be read as new again. A row is renewed at every read the listing is
in, and goes a month after the board stopped showing it.

And what each board's reading has come to: when it was first read, when it
last showed a listing new to it, when it was last asked, and how long it has
been failing — so that a board gone quiet or down is alerted once, a board
that asks for few reads is not read again by every deploy, and a refusal is
not alerted again by every restart.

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

-- One row per board, from its first request on. Epoch seconds throughout.
CREATE TABLE IF NOT EXISTS board_state (
    board         TEXT PRIMARY KEY,
    added         INTEGER,                    -- its first clean read; NULL before
    last_new      INTEGER,                    -- the last read that handed over a listing
    alerted       INTEGER NOT NULL DEFAULT 0, -- the quiet spell since has been alerted
    last_read     INTEGER,                    -- the last request, answered or not
    last_ok       INTEGER,                    -- the last clean read
    failing_since INTEGER NOT NULL DEFAULT 0, -- the first of the failed reads since a clean one
    told          INTEGER NOT NULL DEFAULT 0  -- the failure has been alerted
) WITHOUT ROWID;
"""


def install() -> None:
    store.apply_schema(SCHEMA)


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


def remembers(board: str) -> bool:
    """Whether the ledger holds any listing of this board: a board whose
    answers have all been empty has nothing for the next one to overlap."""
    row = store.conn().execute(
        "SELECT 1 FROM board_seen WHERE board = ? LIMIT 1", (board,)).fetchone()
    return row is not None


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


def _row(board: str):
    return store.conn().execute(
        "SELECT * FROM board_state WHERE board = ?", (board,)).fetchone()


def _set(board: str, sql: str, *args) -> int:
    """Run one UPDATE of the board's row, made first if it is not there yet;
    how many rows it changed."""
    db = store.conn()
    db.execute("INSERT OR IGNORE INTO board_state (board) VALUES (?)", (board,))
    cur = db.execute(f"UPDATE board_state SET {sql} WHERE board = ?", (*args, board))
    db.commit()
    return cur.rowcount


def added(board: str) -> int | None:
    """When the board was first read cleanly; None before. Its first read meets
    everything it already lists, and a listing up before it is not news."""
    row = _row(board)
    return None if row is None or row["added"] is None else int(row["added"])


def begin(board: str, at: int) -> None:
    """The board's first clean read was at `at`: the quiet clock starts here."""
    _set(board, "added = COALESCE(added, ?)", at)


def last_new(board: str) -> int | None:
    """When the board last showed a listing that went to the queue; None before."""
    row = _row(board)
    return None if row is None or row["last_new"] is None else int(row["last_new"])


def renew(board: str, at: int) -> None:
    """The board showed something new at `at`: the quiet spell, if there was
    one, is over."""
    _set(board, "last_new = ?, alerted = 0", at)


def first_quiet(board: str) -> bool:
    """True the first time this quiet spell is reported. Atomic."""
    return _once(board, "alerted")


def read_at(board: str, at: int) -> None:
    """The board was asked at `at`, whatever it answered."""
    _set(board, "last_read = ?", at)


def last_read(board: str) -> int | None:
    """When the board was last asked; None if never."""
    row = _row(board)
    return None if row is None or row["last_read"] is None else int(row["last_read"])


def ok_at(board: str, at: int) -> None:
    """The board read cleanly at `at`, and what it showed is handed over."""
    _set(board, "last_ok = ?", at)


def last_ok(board: str) -> int | None:
    """When the board last read cleanly; None if never."""
    row = _row(board)
    return None if row is None or row["last_ok"] is None else int(row["last_ok"])


def failing(board: str, at: int) -> int:
    """A read of the board failed at `at`: when its run of failures began."""
    _set(board, "failing_since = CASE failing_since WHEN 0 THEN ? ELSE failing_since END", at)
    return int(_row(board)["failing_since"])


def first_told(board: str) -> bool:
    """True the first time this run of failures is alerted. Atomic."""
    return _once(board, "told")


def unflag(board: str, flag: str) -> None:
    """Take back `first_quiet` or `first_told`: the alert they allowed could not
    be sent, and the next read tries it again."""
    _set(board, f"{flag} = 0")


def _once(board: str, flag: str) -> bool:
    """Raise `flag` on the board's row; True only for the call that raised it."""
    db = store.conn()
    cur = db.execute(f"UPDATE board_state SET {flag} = 1 WHERE board = ? AND {flag} = 0",
                     (board,))
    db.commit()
    return cur.rowcount > 0


def cleared(board: str) -> None:
    """The board read cleanly: its run of failures, alerted or not, is over."""
    _set(board, "failing_since = 0, told = 0")
