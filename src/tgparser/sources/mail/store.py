"""The mailbox reader's own state, on the core's connection.

A topic ledger and a pair of IMAP cursors: nothing else in the project has an
opinion about either, which is why they are not in core.store. Declared by
`install()`, called once when the adapter is built.
"""

from ...core import store

SCHEMA = """
-- Forum topics already alerted on, keyed by feed and topic id
-- ('mail:n8n:4120': ids are per forum and both boards use the same range).
-- Outside prune_seen on purpose: a row is a few bytes, and a letter
-- redelivered months later must not turn into a second alert for the topic.
CREATE TABLE IF NOT EXISTS mail_seen (
    topic_id TEXT PRIMARY KEY,
    at       INTEGER NOT NULL
) WITHOUT ROWID;

-- Where the mailbox reader stopped: the folder's UIDVALIDITY and the highest
-- uid handled. Two rows, written a few times a minute.
CREATE TABLE IF NOT EXISTS mail_state (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
) WITHOUT ROWID;
"""


def install() -> None:
    store.apply_schema(SCHEMA)


def claim_topic(topic_id: str) -> bool:
    """True if this forum topic has not been alerted on before. Atomic, so two
    letters about one topic cannot both get through."""
    db = store.conn()
    cur = db.execute(
        "INSERT OR IGNORE INTO mail_seen (topic_id, at) VALUES (?,?)", (topic_id, store.now())
    )
    db.commit()
    return cur.rowcount > 0


def release_topic(topic_id: str) -> None:
    """Give a claim back when the alert did not go out after all, so the next
    read of that letter can try again."""
    db = store.conn()
    db.execute("DELETE FROM mail_seen WHERE topic_id=?", (topic_id,))
    db.commit()


def state(key: str) -> str | None:
    row = store.conn().execute("SELECT value FROM mail_state WHERE key=?", (key,)).fetchone()
    return row["value"] if row else None


def set_state(key: str, value: str) -> None:
    db = store.conn()
    db.execute("INSERT OR REPLACE INTO mail_state (key, value) VALUES (?,?)", (key, value))
    db.commit()
