"""The mailbox reader's own state, on the core's connection.

A topic ledger, a pair of IMAP cursors and the LinkedIn alerts seen so far:
nothing else in the project has an opinion about any of them, which is why
they are not in core.store. Declared by `install()`, called once when the
adapter is built.
"""

from ...core import store

SCHEMA = """
-- Forum topics already alerted on, keyed by feed and topic id
-- ('mail:n8n:4120': ids are per forum and both boards use the same range).
-- Outside prune_seen on purpose: a row is a few bytes, and a letter
-- redelivered months later must not turn into a second alert for the topic.
-- LinkedIn roles live here too ('mail:linkedin:<company>|<title>'), and those
-- expire: see unseen() and claim_role.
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

-- LinkedIn alerts, a feed each ('mail:li:<savedSearchId>'). Not known in
-- advance: an alert made on the site shows up as a letter, and this is where
-- /list and /stats learn its name, restarts included.
CREATE TABLE IF NOT EXISTS mail_feeds (
    source  TEXT PRIMARY KEY,
    title   TEXT NOT NULL,
    last_at INTEGER NOT NULL
) WITHOUT ROWID;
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


def unseen(key: str, ttl: int | None = None) -> bool:
    """True if the ledger does not have `key`, or had it longer than `ttl`
    seconds ago (None: a topic, had for good).

    Asked before the sink, and the claim written after it: a crash between
    the two then leaves a post queued and unclaimed, which the next read finds
    in the sink's own claim. Claimed first, it would be claimed and never
    queued — an order lost in silence.
    """
    row = store.conn().execute("SELECT at FROM mail_seen WHERE topic_id=?", (key,)).fetchone()
    return row is None or (ttl is not None and row["at"] < store.now() - ttl)


def claim_role(key: str, ttl: int) -> bool:
    """claim_topic for a LinkedIn role, which comes back after `ttl` seconds.

    A topic is one topic forever; a role is a company and a title, and the
    company that opens it again in half a year is a new order, not a repeat.
    The clock runs from the claim, not from the last sighting: an agency that
    posts the same title for client after client is not silenced for as long
    as it keeps posting.
    """
    db = store.conn()
    t = store.now()
    cur = db.execute(
        "INSERT INTO mail_seen (topic_id, at) VALUES (?,?)"
        " ON CONFLICT(topic_id) DO UPDATE SET at = excluded.at WHERE mail_seen.at < ?",
        (key, t, t - ttl),
    )
    db.commit()
    return cur.rowcount > 0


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


def touch_feed(source: str, title: str, rename: bool = True) -> None:
    """A letter from this LinkedIn alert, now. The title is the letter's own,
    so an alert renamed on the site is renamed here with its next letter —
    unless `rename` is off: a letter whose head did not read must not turn a
    good name into "? · ?"."""
    db = store.conn()
    db.execute(
        "INSERT INTO mail_feeds (source, title, last_at) VALUES (?,?,?)"
        " ON CONFLICT(source) DO UPDATE SET last_at = excluded.last_at,"
        " title = CASE WHEN ? THEN excluded.title ELSE mail_feeds.title END",
        (source, title, store.now(), rename),
    )
    db.commit()


def feeds():
    return store.conn().execute("SELECT * FROM mail_feeds ORDER BY title").fetchall()
