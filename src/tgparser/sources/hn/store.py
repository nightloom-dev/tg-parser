"""What the Hacker News source has to remember across a restart, on the core's
connection.

One thing only: which month each thread was reported missing for. Kept in
memory, it was forgotten by every deploy, and a thread nobody posts any more was
alerted about again after each one instead of once a month. The cursor stays in
memory on purpose — a restart reads back to HN_MAX_AGE and the claim ledger
drops the repeats. Declared by `install()`, called once when the adapter is built.
"""

from ...core import store

SCHEMA = """
-- One row per thread per month it was reported missing for. A handful of rows a
-- year at most, so never pruned.
CREATE TABLE IF NOT EXISTS hn_missing (
    thread TEXT NOT NULL,   -- a key from sources/hn/threads.py
    month  TEXT NOT NULL,   -- YYYY-MM, UTC
    PRIMARY KEY (thread, month)
) WITHOUT ROWID;
"""


def install() -> None:
    store.apply_schema(SCHEMA)


def first_missing(thread: str, month: str) -> bool:
    """True the first time this thread is reported missing for this month. Atomic."""
    db = store.conn()
    cur = db.execute(
        "INSERT OR IGNORE INTO hn_missing (thread, month) VALUES (?,?)", (thread, month)
    )
    db.commit()
    return cur.rowcount > 0
