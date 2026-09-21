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

-- What the reader made of each letter, so /mail can answer "is the mailbox
-- quiet or is it dropping everything" from the database. Written from the
-- letter already in memory: not one extra IMAP round trip, which is the whole
-- reason this is a table and not a command that opens its own connection.
CREATE TABLE IF NOT EXISTS mail_log (
    at       INTEGER NOT NULL,
    uid      INTEGER NOT NULL DEFAULT 0,
    forum    TEXT NOT NULL,
    verdict  TEXT NOT NULL,
    subject  TEXT,
    sender   TEXT,
    topic_id TEXT
);
"""

# Letters are personal data and a letter is not small. This is a recent-history
# view, not an archive — journald and the mailbox itself both outlive it.
LOG_KEEP = 200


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


def log_letter(
    forum: str, verdict: str, uid: int = 0, subject: str = "",
    sender: str | None = None, topic_id: str | None = None,
) -> None:
    """Record what happened to one letter, and keep the table short."""
    db = store.conn()
    db.execute(
        "INSERT INTO mail_log (at, uid, forum, verdict, subject, sender, topic_id)"
        " VALUES (?,?,?,?,?,?,?)",
        (store.now(), uid, forum, verdict, subject or None, sender, topic_id),
    )
    # Trimming on every insert rather than on a timer: the table is capped at a
    # couple of hundred rows, so the scan is smaller than the loop that would
    # schedule it.
    db.execute(
        "DELETE FROM mail_log WHERE rowid NOT IN"
        " (SELECT rowid FROM mail_log ORDER BY rowid DESC LIMIT ?)",
        (LOG_KEEP,),
    )
    db.commit()


def recent_letters(limit: int = 10):
    """Newest first, straight from the database — never from the mailbox."""
    return store.conn().execute(
        "SELECT * FROM mail_log ORDER BY rowid DESC LIMIT ?", (limit,)
    ).fetchall()


def state(key: str) -> str | None:
    row = store.conn().execute("SELECT value FROM mail_state WHERE key=?", (key,)).fetchone()
    return row["value"] if row else None


def set_state(key: str, value: str) -> None:
    db = store.conn()
    db.execute("INSERT OR REPLACE INTO mail_state (key, value) VALUES (?,?)", (key, value))
    db.commit()
