"""SQLite persistence. Single connection, WAL, stdlib only.

Every write is a handful of microseconds at this volume, so it runs inline on
the event loop instead of behind aiosqlite.

Nothing here knows about a platform. A source that needs private state of its
own — Telegram's access hashes and history cursors, say — declares its table
through `apply_schema` and keeps it in its own package.
"""

import asyncio
import json
import logging
import sqlite3
import time
from collections import Counter
from collections.abc import Collection, Iterable
from datetime import datetime, timedelta

from . import config, users
from .config import cfg

log = logging.getLogger(__name__)

# The `source` value that holds process-wide bookkeeping rather than one feed's
# traffic: the recap claim. Excluded from every per-source report.
GLOBAL = ""

# How long a claim in `seen` is kept. A source that can hand the same post over
# again later than this — a slow feed whose listing reaches further back — has
# to stop reading posts that old on its own, or they come back as new.
CLAIM_KEEP = 7 * 86400

SCHEMA = """
-- Exact claim ledger, keyed by (source, external_id). A watermark alone loses
-- messages when a live event and a history sweep overlap, so each post is
-- claimed individually.
CREATE TABLE IF NOT EXISTS seen (
    source      TEXT NOT NULL,
    external_id TEXT NOT NULL,
    at          INTEGER NOT NULL,
    PRIMARY KEY (source, external_id)
) WITHOUT ROWID;

-- The pipeline's queue. A post is claimed in `seen` the moment it arrives, so
-- from then on this row is the only copy of it: it stays until the pipeline
-- reaches a verdict, through a provider that is down for the night and through
-- a restart, and the next start reads whatever is left first. Oldest first, by id.
CREATE TABLE IF NOT EXISTS pending (
    id          INTEGER PRIMARY KEY,
    source      TEXT NOT NULL,
    external_id TEXT NOT NULL,
    post        TEXT NOT NULL,          -- json: the Post, whole
    at          INTEGER NOT NULL,
    -- 0: waiting for stage 1. 1: through it, so a restart takes the post
    -- straight to stage 2 instead of billing and counting stage 1 twice.
    stage       INTEGER NOT NULL DEFAULT 0,
    -- The order this post became, written in the same transaction as the
    -- order. A restart before its card went out finishes the card, where it
    -- used to fold the post into an order nobody was ever sent.
    order_id    INTEGER,
    -- Tries that ended without a verdict, and how many of those came while
    -- the model was answering other posts — the ones that say it is this post
    -- that fails, not the model. A post is set aside until `not_before`
    -- rather than dropped; see pipeline._setback.
    fails       INTEGER NOT NULL DEFAULT 0,
    strikes     INTEGER NOT NULL DEFAULT 0,
    not_before  REAL NOT NULL DEFAULT 0,
    UNIQUE (source, external_id)
);

-- Everyone who pressed /start, and what they want sent (core/users.py has
-- each field). `subscribers`, the list the feed went to before there were
-- settings, is read into this once per start and otherwise left as it is:
-- see _carry_over_subscribers.
CREATE TABLE IF NOT EXISTS users (
    user_id   INTEGER PRIMARY KEY,   -- Telegram's id, also their DM's chat id
    name      TEXT,                  -- as Telegram last showed it
    username  TEXT,
    joined    INTEGER NOT NULL,
    active    INTEGER NOT NULL,      -- the last command or tap
    settings  TEXT NOT NULL DEFAULT '{}',  -- json: users.Settings
    set_up    INTEGER NOT NULL DEFAULT 0,  -- finished setup; nothing is sent before
    reached   INTEGER NOT NULL DEFAULT 0,  -- the furthest setup step seen (users.STEPS)
    paused    INTEGER NOT NULL DEFAULT 0,
    stopped   INTEGER NOT NULL DEFAULT 0,
    banned    INTEGER NOT NULL DEFAULT 0,
    reachable INTEGER NOT NULL DEFAULT 1,  -- 0: Telegram said they blocked the bot
    plan      TEXT NOT NULL DEFAULT 'free',
    legacy    INTEGER NOT NULL DEFAULT 0,  -- carried over from `subscribers`
    invited   INTEGER                      -- invited to set up, or came on their own
);

-- `targets`, the group topics an older version posted into with /bind, is no
-- longer made or read: cards go to DM subscribers only. A database that has
-- the table keeps it, rows and all; nothing here drops it.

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
    client    TEXT,
    -- The message as posted, whole. The payload only has stage 2's retelling,
    -- and the original outlives a message the client deleted and reads the
    -- same from a chat the reader is not a member of. The card folds it under
    -- its last line; dump_all.py exports it.
    text      TEXT,
    -- The shared «Отписал» an older version kept: json {by, name, at, source,
    -- day}. Read by dump_all.py for the orders that have it, and written by
    -- nothing now: a mark is each user's own (`marks`).
    pitched   TEXT
);

-- «Отписал»: a user's own mark that they wrote to an order's client. Only
-- they see it, on their own card. `filed` is json {source, day, user_day,
-- kinds}: where its counts went — `pitched` under the order's feed and day,
-- the user's own numbers on the day of the tap — so that taking it back takes
-- back those very counts. Kept as long as the order is. See mark().
CREATE TABLE IF NOT EXISTS marks (
    order_id INTEGER NOT NULL,
    user_id  INTEGER NOT NULL,
    at       INTEGER NOT NULL,
    filed    TEXT NOT NULL,
    PRIMARY KEY (order_id, user_id)
) WITHOUT ROWID;

-- Each user's own numbers, per day: the cards they got and the ones they
-- marked «Отписал», by section, niche and where the post came from
-- (match.counted), and whether they used the bot that day at all. Never pruned, unlike the orders and
-- deliveries they count — /me reads a month of them, and the owner's view the
-- whole history. See bump_user() and seen_user().
CREATE TABLE IF NOT EXISTS user_days (
    user_id INTEGER NOT NULL,
    day     TEXT NOT NULL,       -- 'YYYY-MM-DD' in RECAP_TZ
    kind    TEXT NOT NULL,       -- cards | cards:<section> | cards:niche:<niche>
                                 -- | cards:src:<place> | pitched, the same four ways
                                 -- | used (n is 1: a message or a tap that day)
    n       INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, day, kind)
) WITHOUT ROWID;

-- Where each card went: a chat that has it is never sent it again, and a
-- tap redraws the copy it was made on.
CREATE TABLE IF NOT EXISTS deliveries (
    order_id   INTEGER NOT NULL,
    chat_id    INTEGER NOT NULL,
    thread_id  INTEGER NOT NULL DEFAULT 0,
    message_id INTEGER NOT NULL,
    PRIMARY KEY (order_id, chat_id, thread_id)
);

-- Every message the bot owes a user, written down before it is sent: a card
-- (`order_id`, drawn when its turn comes, as its reader sees it then) or any
-- other message (`body`, json {"text": html}). A row leaves when it is sent —
-- a card into `deliveries` in the same transaction — or when its reader no
-- longer gets it; one given up on stays, `lost`, until its order is pruned,
-- so /last can say so. A restart sends what is left: a card is queued once per
-- chat (outbox_card), and never for a chat `deliveries` has it in. Lower
-- `priority` goes first — cards before everything else — and within one, the
-- batches take turns (outbox_due). See outbox_add().
CREATE TABLE IF NOT EXISTS outbox (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id    INTEGER NOT NULL,
    priority   INTEGER NOT NULL,     -- OUTBOX_CARD, OUTBOX_BULK
    batch      TEXT NOT NULL,        -- order:<id> | sample:<user> | broadcast:<id>
    order_id   INTEGER,
    body       TEXT,
    at         REAL NOT NULL,        -- when it was queued
    tries      INTEGER NOT NULL DEFAULT 0,
    not_before REAL NOT NULL DEFAULT 0,
    error      TEXT,                 -- why the last try failed
    lost       INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS outbox_card ON outbox (order_id, chat_id)
    WHERE order_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS outbox_chat ON outbox (chat_id);
CREATE INDEX IF NOT EXISTS outbox_batch ON outbox (batch, lost);

-- What an admin sent every user with /broadcast, and what became of it. A
-- draft until «Отправить», when a row per reader is queued in the outbox in
-- the same transaction (batch `broadcast:<id>`, OUTBOX_BULK). The outbox
-- counts each row here as it leaves — sent, skipped or given up on — and the
-- broadcast is done once none is left, which is when its report goes. See
-- broadcast_send().
CREATE TABLE IF NOT EXISTS broadcasts (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    by       INTEGER NOT NULL,              -- the admin who wrote it
    text     TEXT NOT NULL,                 -- html, as every reader gets it
    at       INTEGER NOT NULL,              -- written
    state    TEXT NOT NULL DEFAULT 'draft', -- draft | sending | done | cancelled
    sent_at  INTEGER,                       -- «Отправить» pressed
    done_at  INTEGER,                       -- nothing of it left in the outbox
    queued   INTEGER NOT NULL DEFAULT 0,
    sent     INTEGER NOT NULL DEFAULT 0,
    skipped  INTEGER NOT NULL DEFAULT 0,    -- its reader stopped, was banned or blocked the bot since
    lost     INTEGER NOT NULL DEFAULT 0     -- given up on
);

-- Authors whose posts are not read: bots, mostly, that post the same fake
-- order into every chat they are in. Keyed by Post.author_key —
-- "<platform>:<id on the platform>" — so one block covers every feed of a
-- platform. Never pruned: a block holds until somebody lifts it. See block().
CREATE TABLE IF NOT EXISTS blocked (
    author   TEXT PRIMARY KEY,
    name     TEXT,               -- the handle the card showed, for /blocked
    by       INTEGER NOT NULL,   -- who blocked it: a Telegram user id
    by_name  TEXT,
    at       INTEGER NOT NULL,
    order_id INTEGER             -- the card it was blocked from; NULL from /block
);

-- Sources an admin switched off with /off: not read until /on. Keyed by the
-- name under SOURCES. Here rather than in .env, so that switching one off
-- takes no deploy, and a restart or a deploy never switches it back on behind
-- the admin's back. See registry.switch and registry.supervise.
CREATE TABLE IF NOT EXISTS sources_off (
    name     TEXT PRIMARY KEY,
    by       INTEGER,            -- who switched it off: a Telegram user id
    by_name  TEXT,
    at       INTEGER NOT NULL
) WITHOUT ROWID;

-- Per-source, per-day counters. Long format (one row per metric) so a new
-- metric never needs an ALTER TABLE. Deliberately outside prune_seen: a few
-- rows a day is nothing, and the whole point is comparing sources over time.
CREATE TABLE IF NOT EXISTS stats (
    day    TEXT NOT NULL,       -- 'YYYY-MM-DD' in RECAP_TZ
    source TEXT NOT NULL,       -- a feed ('reddit:forhire'), a whole platform
                                -- ('reddit': polls, errors — see bump_platform),
                                -- or GLOBAL ('') for process-wide bookkeeping:
                                -- the recap, and the models (see llm_stats)
    kind   TEXT NOT NULL,       -- seen | cheap | passed | smart | orders | maybe | vacancies
                                -- | empty | replies | pitched | dupes | dropped
                                -- | unparsed | failed | blocked | rej:<reason>
    n      INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (day, source, kind)
) WITHOUT ROWID;

-- What became of every post, and why: one row per post, whatever the outcome.
-- The queue forgets a post the moment it has a verdict and `stats` keeps only
-- numbers, so without this a post stage 1 threw away left nothing to read back
-- — not the text, not which model said no, not to which prompt. Kept
-- JOURNAL_DAYS, longer than a claim, and written so that a failed write never
-- costs the post it describes (see pipeline._journal).
CREATE TABLE IF NOT EXISTS journal (
    id          INTEGER PRIMARY KEY,
    source      TEXT NOT NULL,
    external_id TEXT NOT NULL,
    at          INTEGER NOT NULL,   -- when the pipeline (or a source) first had it
    updated     INTEGER NOT NULL,
    -- skipped | queued | stage1 | passed | not_order | rejected | empty
    -- | unparsed | dup | order | blocked | gave_up | unreadable.
    -- See JOURNAL_OUTCOMES.
    outcome     TEXT NOT NULL,
    reason      TEXT,               -- stage 2's reject (in older rows also the
                                    -- pipeline's title_only), or why a source
                                    -- skipped it
    note        TEXT,               -- free text: the last error, a skip's detail
    post        TEXT,               -- json: the Post as the models saw it, minus `raw`
    stage1      TEXT,               -- json: model, prompt, batch, pos, size
    stage2      TEXT,               -- json: model, prompt, the answer as parsed
    order_id    INTEGER,
    dup         TEXT,               -- json: the order it was folded into, how, ratio
    tries       INTEGER NOT NULL DEFAULT 0,  -- attempts that ended without a verdict
    -- An order's own, after the verdict: where the card went. `order` says
    -- the order was stored, not that anybody saw it.
    score       TEXT,               -- no longer written: an older version's,
    reply       TEXT,               -- kept for the rows it wrote
    card        TEXT,               -- json: topics, dms, dry_run
    UNIQUE (source, external_id)
);
CREATE INDEX IF NOT EXISTS journal_updated ON journal (updated);

-- The text behind every prompt version the journal names (llm._version). Not
-- in the repo alone: an older stage 1's depended on DROP_REASONS, and stage 2's
-- is written from the catalog of niches. A row per version,
-- written the first time a model
-- answers under it; never pruned, there are a handful.
CREATE TABLE IF NOT EXISTS prompts (
    version TEXT PRIMARY KEY,
    text    TEXT NOT NULL,
    at      INTEGER NOT NULL
) WITHOUT ROWID;
"""

# Every value `journal.outcome` takes. A post the pipeline was handed ends in
# one of FINAL, or is still in `pending`; one a source turned away is `skipped`.
# `empty` and `hidden` are no longer written and stay for the rows written
# before: `empty` was a post with nothing parsed, which makes a card now, and
# `hidden` an order an older version's filter stored with no card.
JOURNAL_OUTCOMES = (
    "skipped", "queued", "stage1", "passed", "not_order", "rejected", "empty",
    "unparsed", "dup", "order", "hidden", "blocked", "gave_up", "unreadable",
)
JOURNAL_FINAL = frozenset({
    "stage1", "not_order", "rejected", "empty", "dup", "order", "hidden", "blocked",
    "gave_up", "unreadable",
})
# The columns journal() writes, and which of them hold JSON.
_JOURNAL_FIELDS = frozenset({"reason", "note", "post", "stage1", "stage2", "order_id", "dup",
                             "tries", "card"})
_JOURNAL_JSON = frozenset({"stage1", "stage2", "dup", "card"})

_db: sqlite3.Connection


def conn() -> sqlite3.Connection:
    """The shared connection. Source adapters with a table of their own use it."""
    return _db


def apply_schema(sql: str) -> None:
    """Let a source adapter declare its own tables on the shared connection.

    Called from the adapter's constructor, after connect(). Keeps a platform's
    private state — Telegram's access hashes, for instance — out of core's
    schema without giving it a second database file.
    """
    _db.executescript(sql)
    _db.commit()


def _columns(table: str) -> set[str]:
    # A missing table is not an error here: PRAGMA answers with nothing at all.
    # Which is why _recover_interrupted() has to run first — a half-migrated
    # database also has no columns to look at, and would sail past every check
    # below straight into an empty `seen`.
    return {r["name"] for r in _db.execute(f"PRAGMA table_info({table})")}


def _tables() -> set[str]:
    return {r["name"] for r in _db.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _migrate_table(name: str, create: str, copy: str) -> None:
    """Rebuild one table under a new key, in a single transaction.

    DDL is transactional in SQLite, so a crash anywhere inside this rolls the
    whole thing back and the migration simply runs again on the next start.
    Individual statements rather than executescript, which commits before it
    runs and would throw the transaction away.
    """
    log.info("migrating `%s` to source keys", name)
    _db.execute("BEGIN")
    _db.execute(f"ALTER TABLE {name} RENAME TO {name}_v1")
    _db.execute(create)
    _db.execute(copy)
    _db.execute(f"DROP TABLE {name}_v1")
    _db.commit()


def _recover_interrupted() -> None:
    """Undo a migration that died before it was transactional.

    A leftover `<name>_v1` means the old table was renamed and the rest did not
    finish. The old table is the authoritative one — the new one, if it exists
    at all, holds however much of the copy got through — so the rename is put
    back and the migration below runs again from the start. Without this the
    database looks unmigrated-but-empty and the entire backlog is replayed into
    the feed, which is the one thing the migration exists to prevent.
    """
    tables = _tables()
    for name in ("seen", "stats"):
        if f"{name}_v1" not in tables:
            continue
        log.warning("`%s` was left half-migrated; starting that migration over", name)
        _db.execute("BEGIN")
        if name in tables:
            _db.execute(f"DROP TABLE {name}")
        _db.execute(f"ALTER TABLE {name}_v1 RENAME TO {name}")
        _db.commit()


def _migrate_to_source_keys() -> None:
    """One-time move from Telegram-shaped keys to (source, external_id).

    `seen` is the only thing standing between a restart and every message in
    history being replayed into the feed, so its rows are carried over rather
    than left behind: chat -1001234 message 42 becomes ('telegram:-1001234',
    '42'). Runs before SCHEMA, because CREATE TABLE IF NOT EXISTS would
    otherwise quietly keep the old shape.
    """
    _recover_interrupted()

    if "tg_id" in _columns("seen"):
        _migrate_table(
            "seen",
            """CREATE TABLE seen (
                source      TEXT NOT NULL,
                external_id TEXT NOT NULL,
                at          INTEGER NOT NULL,
                PRIMARY KEY (source, external_id)
            ) WITHOUT ROWID""",
            """INSERT OR IGNORE INTO seen (source, external_id, at)
                SELECT 'telegram:' || tg_id, CAST(msg_id AS TEXT), at FROM seen_v1""",
        )

    if "tg_id" in _columns("stats"):
        _migrate_table(
            "stats",
            """CREATE TABLE stats (
                day    TEXT NOT NULL,
                source TEXT NOT NULL,
                kind   TEXT NOT NULL,
                n      INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (day, source, kind)
            ) WITHOUT ROWID""",
            f"""INSERT OR IGNORE INTO stats (day, source, kind, n)
                SELECT day,
                       CASE WHEN tg_id = 0 THEN '{GLOBAL}' ELSE 'telegram:' || tg_id END,
                       kind, n
                FROM stats_v1""",
        )


def connect() -> sqlite3.Connection:
    global _db
    # Reconnecting is a test-only path, but leaking the old handle there leaks
    # a file lock with it.
    if (previous := globals().get("_db")) is not None:
        previous.close()
    _db = sqlite3.connect(cfg.db_path, check_same_thread=False)
    _db.row_factory = sqlite3.Row
    _db.execute("PRAGMA journal_mode=WAL")
    _db.execute("PRAGMA synchronous=NORMAL")
    _migrate_to_source_keys()
    _db.executescript(SCHEMA)
    # CREATE TABLE IF NOT EXISTS never adds a column to a table that already
    # exists, so new columns need saying out loud.
    for table, column, decl in (
        ("orders", "text_hash", "TEXT"),
        ("orders", "client", "TEXT"),
        ("orders", "text", "TEXT"),
        ("orders", "pitched", "TEXT"),
        # The queue as its first version wrote it had none of these.
        ("pending", "stage", "INTEGER NOT NULL DEFAULT 0"),
        ("pending", "order_id", "INTEGER"),
        ("pending", "fails", "INTEGER NOT NULL DEFAULT 0"),
        ("pending", "strikes", "INTEGER NOT NULL DEFAULT 0"),
        ("pending", "not_before", "REAL NOT NULL DEFAULT 0"),
        ("journal", "score", "TEXT"),
        ("journal", "reply", "TEXT"),
        ("journal", "card", "TEXT"),
        ("users", "reached", "INTEGER NOT NULL DEFAULT 0"),
    ):
        if column not in _columns(table):
            _db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
    # After the migration, not in SCHEMA: an index cannot be declared on a column
    # an already-existing table has only just grown.
    _db.execute("CREATE INDEX IF NOT EXISTS orders_recent ON orders (created_at)")
    _db.execute("CREATE INDEX IF NOT EXISTS orders_hash ON orders (text_hash)")
    _db.commit()
    _carry_over_subscribers()
    return _db


def _carry_over_subscribers() -> None:
    """Everyone the feed went to before there were settings becomes a user who
    has not set up yet, marked `legacy` so the bot invites them once.

    Run at every start and harmless at every one: a row already in `users` is
    left as it is, and `subscribers` is read and never written or dropped, so
    a rollback to the version before still finds its list. One transaction,
    so a crash halfway carries over nobody rather than some.
    """
    if "subscribers" not in _tables():
        return
    with _db:
        cur = _db.execute(
            "INSERT OR IGNORE INTO users (user_id, joined, active, legacy)"
            " SELECT user_id, added_at, added_at, 1 FROM subscribers"
        )
    if cur.rowcount > 0:
        log.info("%d subscriber(s) of the old feed carried over as users", cur.rowcount)


def now() -> int:
    return int(time.time())


# --- the claim ledger --------------------------------------------------------

def claim(source: str, external_id: str) -> bool:
    """True if this post has not been processed before. Atomic."""
    cur = _db.execute(
        "INSERT OR IGNORE INTO seen (source, external_id, at) VALUES (?,?,?)",
        (source, external_id, now()),
    )
    _db.commit()
    return cur.rowcount > 0


# --- the pipeline's queue ----------------------------------------------------

def admit(source: str, external_id: str, post: str) -> bool:
    """Claim a post and queue it, in one transaction. True if it was new.

    Together or not at all: a claim without its row is a post nobody will ever
    read, and a row without its claim would be read twice.
    """
    with _db:
        cur = _db.execute(
            "INSERT OR IGNORE INTO seen (source, external_id, at) VALUES (?,?,?)",
            (source, external_id, now()),
        )
        if cur.rowcount <= 0:
            return False
        _db.execute(
            "INSERT OR IGNORE INTO pending (source, external_id, post, at) VALUES (?,?,?,?)",
            (source, external_id, post, now()),
        )
    return True


def enqueue(source: str, external_id: str, post: str) -> None:
    """Queue a post without claiming it. scripts/replay.py runs the same capture
    again and again, and the claim ledger would throw it all away after the first."""
    _db.execute(
        "INSERT OR IGNORE INTO pending (source, external_id, post, at) VALUES (?,?,?,?)",
        (source, external_id, post, now()),
    )
    _db.commit()


def pending(limit: int) -> list[sqlite3.Row]:
    """The oldest posts due for stage 1. Ids first, so a long queue costs an
    index scan rather than parsing posts nobody asked for."""
    ids = [r["id"] for r in _db.execute(
        "SELECT id FROM pending WHERE stage = 0 AND not_before <= ? ORDER BY id LIMIT ?",
        (time.time(), limit),
    )]
    return _posts(ids)


def due_past_stage_1(skip: Collection[int]) -> list[sqlite3.Row]:
    """Posts through stage 1 and due for what comes after it, minus `skip` —
    the ones something is already working on."""
    ids = [r["id"] for r in _db.execute(
        "SELECT id FROM pending WHERE stage > 0 AND not_before <= ? ORDER BY id", (time.time(),)
    ) if r["id"] not in skip]
    return _posts(ids)


def _posts(ids: list[int]) -> list[sqlite3.Row]:
    if not ids:
        return []
    return _db.execute(
        f"SELECT id, source, external_id, post, order_id FROM pending"
        f" WHERE id IN ({_marks(ids)}) ORDER BY id", ids
    ).fetchall()


def next_due(stage: int) -> float | None:
    """When the earliest post set aside at `stage` (0, or past stage 1) is due
    again, if any is."""
    row = _db.execute(
        "SELECT MIN(not_before) at FROM pending WHERE not_before > ? AND"
        + (" stage = 0" if stage == 0 else " stage > 0"),
        (time.time(),),
    ).fetchone()
    return row["at"]


def set_aside(pending_id: int, not_before: float, strike: bool) -> tuple[int, int]:
    """A try without a verdict: counted, and the post put off until
    `not_before`. Answers (fails, strikes) as they stand now."""
    with _db:
        _db.execute(
            "UPDATE pending SET fails = fails + 1, strikes = strikes + ?, not_before = ?"
            " WHERE id = ?",
            (int(strike), not_before, pending_id),
        )
    row = _db.execute("SELECT fails, strikes FROM pending WHERE id = ?", (pending_id,)).fetchone()
    return (row["fails"], row["strikes"]) if row else (0, 0)


def pending_count(stage: int | None = None) -> int:
    sql, args = "SELECT COUNT(*) c FROM pending", ()
    if stage is not None:
        sql, args = sql + " WHERE stage = ?", (stage,)
    return int(_db.execute(sql, args).fetchone()["c"])


def screened(passed: Iterable[int], dropped: Iterable[int]) -> None:
    """Stage 1's answer on a batch, in one transaction: the posts it let
    through move on, with stage 2's tries still to come, and the rest leave
    the queue."""
    passed, dropped = list(passed), list(dropped)
    with _db:
        if passed:
            _db.execute(
                "UPDATE pending SET stage = 1, fails = 0, strikes = 0, not_before = 0"
                f" WHERE id IN ({_marks(passed)})",
                passed,
            )
        if dropped:
            _db.execute(f"DELETE FROM pending WHERE id IN ({_marks(dropped)})", dropped)


def done(ids: Iterable[int]) -> None:
    """Off the queue: the pipeline has its verdict on these."""
    ids = list(ids)
    if not ids:
        return
    _db.execute(f"DELETE FROM pending WHERE id IN ({_marks(ids)})", ids)
    _db.commit()


def _marks(ids: Collection[int]) -> str:
    return ",".join("?" * len(ids))


# How often the retention sweep runs. It used to ride on the Telegram sweep
# loop, which meant a deployment reading anything else pruned nothing at all —
# `seen` grew a row per post forever and `deliveries` kept rows whose orders
# were long gone.
PRUNE_INTERVAL = 3600


async def prune_loop() -> None:
    """Retention, on its own schedule, independent of any source."""
    while True:
        await asyncio.sleep(PRUNE_INTERVAL)
        try:
            prune_seen()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("prune failed")


def prune_seen(max_age: int = CLAIM_KEEP) -> None:
    claims = _db.execute("DELETE FROM seen WHERE at < ?", (now() - max_age,)).rowcount
    # Orders have to outlive the dedup window, or a repost that lands just
    # inside it would find nothing left to collapse into.
    orders = _db.execute(
        "DELETE FROM orders WHERE created_at < ?", (now() - max(max_age, cfg.dedup_window),)
    ).rowcount
    sent = _db.execute(
        "DELETE FROM deliveries WHERE order_id NOT IN (SELECT id FROM orders)"
    ).rowcount
    # A mark lives as long as its order: its counts stay, like every counter.
    _db.execute("DELETE FROM marks WHERE order_id NOT IN (SELECT id FROM orders)")
    # A card whose order is gone can no longer be drawn, whether it was still
    # queued or given up on; any other message given up on is kept as long.
    _db.execute("DELETE FROM outbox WHERE order_id IS NOT NULL"
                " AND order_id NOT IN (SELECT id FROM orders)")
    _db.execute("DELETE FROM outbox WHERE order_id IS NULL AND lost = 1 AND at < ?",
                (now() - max_age,))
    # A post still queued after as long as its claim is kept has been tried
    # all week and never answered — and past this point its source could hand
    # it over again anyway. Named one by one: this is the only place a queued
    # post is ever given up.
    stale = _db.execute(
        "SELECT source, external_id, fails FROM pending WHERE at < ?", (now() - max_age,)
    ).fetchall()
    for row in stale:
        log.error("gave up on %s/%s: queued for a week, %d tries without a verdict",
                  row["source"], row["external_id"], row["fails"])
    _db.execute("DELETE FROM pending WHERE at < ?", (now() - max_age,))
    _db.commit()
    # The journal after the queue, each write on its own: bookkeeping that
    # fails must not hold back a sweep the queue depends on.
    journal = 0
    try:
        for row in stale:
            journal_given_up(row["source"], row["external_id"], row["fails"])
        # By its last word, not its first, and never under a post still queued:
        # its row is all the give-up a week later has to write to. Swept
        # whatever JOURNAL_DAYS says now, so turning it to 0 empties it too.
        journal = _db.execute(
            "DELETE FROM journal WHERE updated < ? AND NOT EXISTS (SELECT 1 FROM pending p"
            " WHERE p.source = journal.source AND p.external_id = journal.external_id)",
            (now() - cfg.journal_days * 86400,),
        ).rowcount
        _db.commit()
    except Exception:
        _db.rollback()
        log.warning("retention: the journal could not be swept", exc_info=True)
    # Only when it removed something: the sweep runs hourly, and twenty-four
    # lines a day of "nothing to do" is a tenth of the buffer /logs reads from.
    if claims or orders or sent or journal:
        log.info("retention: %d claim(s), %d order(s), %d delivery row(s), %d journal"
                 " row(s) removed", claims, orders, sent, journal)


# --- users -------------------------------------------------------------------

def _user(row: sqlite3.Row) -> users.User:
    return users.User(
        id=row["user_id"], name=row["name"], username=row["username"],
        joined=row["joined"], active=row["active"],
        settings=users.Settings.from_json(row["settings"]),
        set_up=bool(row["set_up"]), reached=row["reached"], paused=bool(row["paused"]),
        stopped=bool(row["stopped"]), banned=bool(row["banned"]),
        reachable=bool(row["reachable"]), plan=row["plan"],
        legacy=bool(row["legacy"]), invited=row["invited"],
    )


def user(user_id: int) -> users.User | None:
    row = _db.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
    return _user(row) if row else None


def seen_user(user_id: int, name: str | None = None,
              username: str | None = None) -> users.User | None:
    """Someone already a user did something: when, under what name, and that
    Telegram can reach them again — a message from them is the proof. A legacy
    user who came back on their own needs no invitation. None for someone who
    never pressed /start: a command alone makes nobody a user."""
    at = now()
    with _db:
        cur = _db.execute(
            "UPDATE users SET active = ?, reachable = 1, invited = IFNULL(invited, ?),"
            " name = IFNULL(?, name), username = IFNULL(?, username) WHERE user_id = ?",
            (at, at, name, username, user_id),
        )
        if cur.rowcount:
            # A row a day for whoever used the bot: `active` keeps only the
            # last moment, and the owner's "active this week" asks of a range.
            _db.execute("INSERT OR IGNORE INTO user_days (user_id, day, kind, n)"
                        " VALUES (?, ?, 'used', 1)", (user_id, day_at(at)))
    return user(user_id)


def join(user_id: int, name: str | None = None, username: str | None = None) -> users.User:
    """/start: the user, made if they are new."""
    at = now()
    _db.execute(
        "INSERT OR IGNORE INTO users (user_id, name, username, joined, active, plan)"
        " VALUES (?,?,?,?,?,?)",
        (user_id, name, username, at, at, users.DEFAULT_PLAN),
    )
    return seen_user(user_id, name, username)  # type: ignore[return-value]


def save_settings(user_id: int, settings: users.Settings) -> None:
    _db.execute("UPDATE users SET settings = ? WHERE user_id = ?",
                (settings.to_json(), user_id))
    _db.commit()


def setup_step(user_id: int, step: int) -> None:
    """The user saw this step of the setup (an index of users.STEPS): kept
    when it is further than any before it, for the owner's funnel."""
    _db.execute("UPDATE users SET reached = ? WHERE user_id = ? AND reached < ?",
                (step, user_id, step))
    _db.commit()


# The flags a command or a button sets. Named here, not taken from the caller,
# because they go into the SQL.
_FLAGS = frozenset({"set_up", "paused", "stopped", "banned", "reachable"})


# What a flag that changes counts under GLOBAL, on the day it changes: who
# left and who came back over a period, which the flags — the state now —
# cannot say. A user who blocked the bot is counted the first time Telegram
# refuses them, once.
_MOVES = {("paused", True): "user:paused", ("stopped", True): "user:stopped",
          ("paused", False): "user:resumed", ("stopped", False): "user:resumed",
          ("reachable", False): "user:unreachable"}


def set_flag(user_id: int, flag: str, on: bool) -> bool:
    """True when the flag changed: what tells a first refusal from Telegram
    from the ones after it, or a ban from a ban already there. A pause, a
    stop, a return from either and a blocked bot are counted (`_MOVES`) in
    the same transaction."""
    if flag not in _FLAGS:
        raise ValueError(f"{flag!r} is not a user flag")
    with _db:
        cur = _db.execute(f"UPDATE users SET {flag} = ? WHERE user_id = ? AND {flag} != ?",
                          (int(on), user_id, int(on)))
        if cur.rowcount and (kind := _MOVES.get((flag, bool(on)))):
            _count(GLOBAL, kind)
    return cur.rowcount > 0


def resume(user_id: int) -> bool:
    """Neither paused nor stopped any more — /resume, «Включить ленту» —
    counted `user:resumed` once, whichever of the two it undid. True when
    either was on."""
    with _db:
        cur = _db.execute("UPDATE users SET paused = 0, stopped = 0"
                          " WHERE user_id = ? AND (paused = 1 OR stopped = 1)", (user_id,))
        if cur.rowcount:
            _count(GLOBAL, "user:resumed")
    return cur.rowcount > 0


def ban(user_id: int, on: bool = True) -> bool:
    """A banned user gets a short refusal to everything and no cards; /ban
    and /unban call this. True when it changed. What was queued for them is
    the caller's to drop (outbox_skip)."""
    return set_flag(user_id, "banned", on)


def set_plan(user_id: int, plan: str) -> bool:
    """True when the plan changed. Which plans there are is users.plans()'s,
    and what one allows users.allows()'s; nothing here reads the name."""
    cur = _db.execute("UPDATE users SET plan = ? WHERE user_id = ? AND plan IS NOT ?",
                      (plan, user_id, plan))
    _db.commit()
    return cur.rowcount > 0


def find_user(ref: str) -> users.User | None:
    """A user by what an admin types: their id, or their username with or
    without the @, in any case. Two users who held one username in turn: the
    one active last, who has it now."""
    ref = ref.strip()
    if ref.lstrip("-").isdigit() and len(ref) <= 20:
        return user(int(ref))
    name = ref.removeprefix("@")
    if not name:
        return None
    row = _db.execute("SELECT * FROM users WHERE username = ? COLLATE NOCASE"
                      " ORDER BY active DESC LIMIT 1", (name,)).fetchone()
    return _user(row) if row else None


def audience() -> list[int]:
    """Whom a broadcast goes to: every user who has not stopped the bot, been
    banned or blocked it (users.User.takes_messages) — paused and not yet set
    up included."""
    return [r[0] for r in _db.execute(
        "SELECT user_id FROM users WHERE reachable = 1 AND stopped = 0 AND banned = 0"
        " ORDER BY user_id")]


def active_users() -> list[users.User]:
    """Everyone anything is sent to: set up, and not paused, stopped, banned
    or unreachable — before what each one wants is matched."""
    return [_user(r) for r in _db.execute(
        "SELECT * FROM users WHERE set_up = 1 AND reachable = 1 AND paused = 0"
        " AND stopped = 0 AND banned = 0 ORDER BY user_id")]


def count_users() -> int:
    return _db.execute("SELECT COUNT(*) FROM users").fetchone()[0]


def latest_users(limit: int) -> list[users.User]:
    """The users who pressed /start last, newest first."""
    return [_user(r) for r in _db.execute(
        "SELECT * FROM users ORDER BY joined DESC, user_id DESC LIMIT ?", (limit,))]


def user_counts(first_day: str, last_day: str) -> dict[str, int]:
    """The owner's numbers about the users. As they are now: `total`,
    `set_up`, `gets_cards` (as active_users), and each flag — `paused`,
    `stopped`, `unreachable`, `banned` — on its own, so one user can be in
    two. Over an inclusive range of days: `new`, who joined on one of them,
    and `new_set_up`, those of them who have finished setup; `got_cards`, who
    was sent a card on one of them; `used`, who wrote to the bot or tapped a
    button themselves (user_days `used`) and is not banned — a card arriving
    is not the user doing anything, and a banned user's taps are refused;
    `marked`, who pressed «Отписал»; and `active`, who did either of the
    first two."""
    start, end = day_span(first_day, last_day)
    row = _db.execute(
        "SELECT COUNT(*) total, TOTAL(set_up) set_up,"
        " TOTAL(set_up = 1 AND reachable = 1 AND paused = 0 AND stopped = 0 AND banned = 0)"
        " gets_cards, TOTAL(paused) paused, TOTAL(stopped) stopped,"
        " TOTAL(reachable = 0) unreachable, TOTAL(banned) banned,"
        " TOTAL(joined >= ? AND joined < ?) new,"
        " TOTAL(joined >= ? AND joined < ? AND set_up = 1) new_set_up FROM users",
        (start, end, start, end)).fetchone()
    active, got, used, marked = _db.execute(
        "SELECT COUNT(DISTINCT CASE WHEN kind IN ('cards', 'used') THEN d.user_id END),"
        " COUNT(DISTINCT CASE WHEN kind = 'cards' THEN d.user_id END),"
        " COUNT(DISTINCT CASE WHEN kind = 'used' AND banned = 0 THEN d.user_id END),"
        " COUNT(DISTINCT CASE WHEN kind = 'pitched' THEN d.user_id END)"
        " FROM user_days d JOIN users u ON u.user_id = d.user_id"
        " WHERE day BETWEEN ? AND ? AND kind IN ('cards', 'used', 'pitched') AND n > 0",
        (first_day, last_day)).fetchone()
    return {key: int(n) for key, n in dict(row).items()} | {
        "active": active, "got_cards": got, "used": used, "marked": marked}


def setup_funnel(first_day: str, last_day: str) -> list[int]:
    """Of the users who joined over an inclusive range of days, how many got
    at least as far as each step of users.STEPS: the first is all of them,
    the last those who finished. One who has set up counts as through every
    step, whatever `reached` says — it is kept only since the funnel was."""
    start, end = day_span(first_day, last_day)
    done = users.DONE_STEP
    row = _db.execute(
        "SELECT " + ", ".join(
            f"TOTAL(MAX(reached, set_up * {done}) >= {i})" for i in range(done + 1))
        + " FROM users WHERE joined >= ? AND joined < ?", (start, end)).fetchone()
    return [int(n) for n in row]


def card_spread(first_day: str, last_day: str) -> list[int]:
    """How many cards each user who got any was sent over an inclusive range
    of days, the fewest first: how evenly the feed is shared out."""
    return [int(r[0]) for r in _db.execute(
        "SELECT SUM(n) total FROM user_days WHERE day BETWEEN ? AND ? AND kind = 'cards'"
        " GROUP BY user_id HAVING total > 0 ORDER BY total", (first_day, last_day))]


def flooded(first_day: str, last_day: str, per_day: int) -> int:
    """How many users were sent `per_day` cards or more on one day of an
    inclusive range."""
    return _db.execute(
        "SELECT COUNT(DISTINCT user_id) FROM user_days WHERE day BETWEEN ? AND ?"
        " AND kind = 'cards' AND n >= ?", (first_day, last_day, per_day)).fetchone()[0]


def quiet_users(first_day: str, last_day: str) -> list[users.User]:
    """The users who get cards now, were there before `first_day` began and
    were sent none over the inclusive range: a feed that is on and silent —
    most often settings too narrow for what is posted. The flags are read as
    they are now: a pause taken off yesterday is not remembered, and reads
    the same. The longest here first."""
    start, _ = day_span(first_day, last_day)
    return [_user(r) for r in _db.execute(
        "SELECT * FROM users WHERE set_up = 1 AND reachable = 1 AND paused = 0"
        " AND stopped = 0 AND banned = 0 AND joined < ? AND user_id NOT IN"
        " (SELECT user_id FROM user_days WHERE day BETWEEN ? AND ? AND kind = 'cards' AND n > 0)"
        " ORDER BY joined, user_id", (start, first_day, last_day))]


def top_users(first_day: str, last_day: str, limit: int) -> list[tuple[users.User, int, int]]:
    """(user, cards, marks) of those who pressed «Отписал» or were sent a
    card over an inclusive range, the most marks first, then the most
    cards."""
    rows = _db.execute(
        "SELECT user_id, TOTAL(CASE WHEN kind = 'cards' THEN n END) cards,"
        " TOTAL(CASE WHEN kind = 'pitched' THEN n END) marks FROM user_days"
        " WHERE day BETWEEN ? AND ? AND kind IN ('cards', 'pitched')"
        " AND user_id IN (SELECT user_id FROM users)"
        " GROUP BY user_id HAVING cards > 0 OR marks > 0"
        " ORDER BY marks DESC, cards DESC, user_id LIMIT ?", (first_day, last_day, limit))
    return [(found, int(r["cards"]), int(r["marks"]))
            for r in rows.fetchall() if (found := user(r["user_id"]))]


def cohorts(weeks: int) -> list[dict]:
    """The users by the week they joined, the last `weeks` of them, oldest
    first. A week is a calendar one, Monday to Sunday, so a user stays in
    their row from one reading to the next; the newest is the one going on
    (`open`). For each: `first` and `last`, its days; `joined`; `set_up`;
    `now`, whose feed is on today; and `week2` and `week5`, who came back
    themselves — wrote or tapped (user_days `used`) — on days 7–13 and 28–34
    after their own first day, None while those days are not all behind us.
    A card arriving is not coming back: counted, the two would only repeat
    whose feed was still on."""
    today = day()
    monday = -datetime.strptime(today, "%Y-%m-%d").weekday()
    out = []
    for back in range(weeks - 1, -1, -1):
        first, last = day(monday - back * 7), day(monday - back * 7 + 6)
        start, end = day_span(first, last)
        people = _db.execute(
            "SELECT user_id, joined, set_up, reachable, paused, stopped, banned FROM users"
            " WHERE joined >= ? AND joined < ?", (start, end)).fetchall()
        row = {"first": first, "last": last, "open": last >= today, "joined": len(people),
               "set_up": sum(r["set_up"] for r in people),
               "now": sum(1 for r in people if r["set_up"] and r["reachable"]
                          and not (r["paused"] or r["stopped"] or r["banned"]))}
        for key, since in (("week2", 7), ("week5", 28)):
            # The youngest of the week has to have lived those days through.
            if day_at(end - 1 + (since + 6) * 86400) >= today:
                row[key] = None
                continue
            kept = 0
            for r in people:
                born = datetime.fromtimestamp(r["joined"], config.tz())
                days = [(born + timedelta(days=n)).strftime("%Y-%m-%d")
                        for n in (since, since + 6)]
                kept += _db.execute(
                    "SELECT 1 FROM user_days WHERE user_id = ? AND day BETWEEN ? AND ?"
                    " AND kind = 'used' AND n > 0 LIMIT 1",
                    (r["user_id"], *days)).fetchone() is not None
            row[key] = kept
        out.append(row)
    return out


# Subscribers of the old feed who have not set up and were never asked to.
_OWED_INVITE = ("legacy = 1 AND set_up = 0 AND invited IS NULL"
                " AND stopped = 0 AND banned = 0 AND reachable = 1")
# The batch of the old subscribers' invitation in the outbox.
INVITE = "invite"


def to_invite() -> list[users.User]:
    """Subscribers of the old feed the one message inviting them to set up is
    still owed to."""
    return [_user(r) for r in _db.execute(
        f"SELECT * FROM users WHERE {_OWED_INVITE} ORDER BY user_id")]


def invite_queue(body: dict) -> int:
    """The invitation, `body` ({"text": html, "markup": buttons}), queued in
    the outbox at OUTBOX_BULK for everyone still owed it, each marked invited
    in the same transaction: neither a restart nor a second start queues it
    twice. How many were queued; the sender is woken by the caller."""
    text, at = json.dumps(body, ensure_ascii=False), time.time()
    with _db:
        ids = [r[0] for r in _db.execute(
            f"SELECT user_id FROM users WHERE {_OWED_INVITE} ORDER BY user_id")]
        _db.executemany("UPDATE users SET invited = ? WHERE user_id = ?",
                        [(int(at), i) for i in ids])
        _db.executemany(
            "INSERT INTO outbox (chat_id, priority, batch, body, at) VALUES (?,?,?,?,?)",
            [(i, OUTBOX_BULK, INVITE, text, at) for i in ids])
    return len(ids)


def user_stats(first_day: str, last_day: str) -> dict[str, int]:
    """{kind: n} of the counters about users over an inclusive range, kept
    under GLOBAL as `user:<what>` (set_flag's `_MOVES`): `user:paused`,
    `user:stopped`, `user:resumed`, and `user:unreachable`, a user found to
    have blocked the bot."""
    rows = _db.execute(
        "SELECT kind, SUM(n) n FROM stats WHERE day BETWEEN ? AND ? AND source = ?"
        " AND kind LIKE 'user:%' GROUP BY kind",
        (first_day, last_day, GLOBAL),
    )
    return {row["kind"]: int(row["n"]) for row in rows}


def _family(prefix: str, first_day: str, last_day: str) -> dict[str, int]:
    """{kind without `prefix`: n} of the GLOBAL counters that start with it,
    over an inclusive range."""
    rows = _db.execute(
        "SELECT kind, SUM(n) n FROM stats WHERE day BETWEEN ? AND ? AND source = ?"
        " AND kind LIKE ? GROUP BY kind", (first_day, last_day, GLOBAL, prefix + "%"))
    return {row["kind"][len(prefix):]: int(row["n"]) for row in rows}


# How long a card took from its post to its reader, as record_delivery files
# it: the first bucket it fits, in seconds, by the name it is counted under
# (`lag:<place>:<bucket>`); LAG_LATE is anything longer.
LAG_BUCKETS = ((60, "1m"), (300, "5m"), (900, "15m"), (3600, "1h"), (6 * 3600, "6h"))
LAG_LATE = "late"


def lag_kind(place: str, seconds: float) -> str:
    """The counter a card that took `seconds` from post to reader goes under."""
    bucket = next((name for limit, name in LAG_BUCKETS if seconds <= limit), LAG_LATE)
    return f"lag:{place}:{bucket}"


def lag_stats(first_day: str, last_day: str) -> dict[str, dict[str, int]]:
    """{place: {bucket: cards}} over an inclusive range: how long the cards
    delivered on those days took from their post to their reader."""
    out: dict[str, dict[str, int]] = {}
    for kind, n in _family("lag:", first_day, last_day).items():
        place, _, bucket = kind.rpartition(":")
        out.setdefault(place, {})[bucket] = n
    return out


def count_command(name: str) -> None:
    """A command a user sent, counted for the day under GLOBAL as `cmd:<name>`."""
    bump(GLOBAL, f"cmd:{name}")


def command_stats(first_day: str, last_day: str) -> dict[str, int]:
    """{command: times sent} over an inclusive range."""
    return _family("cmd:", first_day, last_day)


def delivery_stats(first_day: str, last_day: str) -> dict[str, int]:
    """{kind: n} of what the outbox counted under GLOBAL over an inclusive
    range: `delivery:lost`, every message given up on, and
    `delivery:skipped`, the ones dropped because their reader no longer gets
    them."""
    rows = _db.execute(
        "SELECT kind, SUM(n) n FROM stats WHERE day BETWEEN ? AND ? AND source = ?"
        " AND kind LIKE 'delivery:%' GROUP BY kind",
        (first_day, last_day, GLOBAL),
    )
    return {row["kind"]: int(row["n"]) for row in rows}


def _bump_user(user_id: int, kinds: Iterable[str], n: int = 1, on: str | None = None) -> None:
    """Add `n` to each of the user's `kinds` on day `on` (today by default).
    Part of the caller's transaction: no commit here."""
    _db.executemany(
        "INSERT INTO user_days (user_id, day, kind, n) VALUES (?,?,?,?)"
        " ON CONFLICT(user_id, day, kind) DO UPDATE SET n = n + excluded.n",
        [(user_id, on or day(), kind, n) for kind in kinds],
    )


def user_numbers(user_id: int, first_day: str, last_day: str) -> dict[str, int]:
    """{kind: n} of one user's own numbers over an inclusive range of days:
    what /me reads."""
    rows = _db.execute(
        "SELECT kind, SUM(n) n FROM user_days WHERE user_id = ? AND day BETWEEN ? AND ?"
        " GROUP BY kind", (user_id, first_day, last_day))
    return {row["kind"]: int(row["n"]) for row in rows if row["n"]}


def all_user_numbers(first_day: str, last_day: str) -> dict[str, int]:
    """{kind: n} of every user's own numbers together over a range: the
    cards delivered and marked, by section and niche, for the owner's view."""
    rows = _db.execute(
        "SELECT kind, SUM(n) n FROM user_days WHERE day BETWEEN ? AND ? GROUP BY kind",
        (first_day, last_day))
    return {row["kind"]: int(row["n"]) for row in rows if row["n"]}


# --- orders ------------------------------------------------------------------

# An order whose author is blocked is nobody's to fold into: a bot that copied
# a real order got there first, and the client posting it after would end up a
# link on a card marked as the bot's. IFNULL, because NULL NOT IN (…) is NULL.
_NOT_BLOCKED = ("IFNULL(json_extract(payload, '$.author.key'), '')"
                " NOT IN (SELECT author FROM blocked)")


def _side(tiers: tuple[str, ...] | None) -> tuple[str, tuple]:
    """Orders of these tiers only, as SQL: what a new order may be folded into
    (pipeline.FOLDS_INTO). An order stored before tiers were is tier A. None
    is every tier."""
    if tiers is None:
        return "", ()
    marks = ",".join("?" * len(tiers))
    return f" AND IFNULL(json_extract(payload, '$.tier'), 'a') IN ({marks})", tuple(tiers)


# An order whose card reaches nobody whatever the settings is no fold target
# either: folded into it, a repost would reach nobody too, counted only as a
# dupe. That is one an older version's filter kept from every chat (`hidden`),
# and one with no niche (match.deliverable): stage 2 named none of the
# catalog's (`{}`), or it was stored before niches were — every order of the
# team's feed, a day of fold targets after the deploy. Read on its own, the
# repost gets a card of its own.
_FOLDABLE = (" AND json_extract(payload, '$.hidden') IS NULL"
             " AND json_type(payload, '$.niches') = 'object'"
             " AND json_extract(payload, '$.niches') <> '{}'")


def recent_orders(window: int, limit: int = 600, tiers: tuple[str, ...] | None = None
                  ) -> list[sqlite3.Row]:
    """Dedup candidates, newest first — the most likely match is the most recent."""
    side, args = _side(tiers)
    return _db.execute(
        f"SELECT id, norm, client FROM orders WHERE created_at > ? AND {_NOT_BLOCKED}{side}"
        f"{_FOLDABLE} ORDER BY id DESC LIMIT ?",
        (now() - window, *args, limit),
    ).fetchall()


def orders_since(at: float) -> list[sqlite3.Row]:
    """Orders stored after `at`, oldest first, whose author is not blocked:
    what a user who has just set up is shown of the last day."""
    return _db.execute(
        f"SELECT id, payload FROM orders WHERE created_at > ? AND {_NOT_BLOCKED} ORDER BY id",
        (at,)).fetchall()


def owed(order_id: int, chat_id: int) -> bool:
    """Whether the chat has this order's card, or is still to be sent it."""
    return delivered(order_id, chat_id) or _db.execute(
        "SELECT 1 FROM outbox WHERE order_id = ? AND chat_id = ? AND lost = 0",
        (order_id, chat_id)).fetchone() is not None


def order_by_hash(text_hash: str, window: int, tiers: tuple[str, ...] | None = None
                  ) -> int | None:
    """The order this exact message already produced, if it is still in window
    and its author is not blocked."""
    if not text_hash:
        return None
    side, args = _side(tiers)
    row = _db.execute(
        f"SELECT id FROM orders WHERE text_hash=? AND created_at > ? AND {_NOT_BLOCKED}{side}"
        f"{_FOLDABLE} ORDER BY id DESC LIMIT 1",
        (text_hash, now() - window, *args),
    ).fetchone()
    return int(row["id"]) if row else None


def insert_order(
    norm: str, payload: dict, links: list[str], text_hash: str = "", client: str | None = None,
    text: str = "", pending_id: int | None = None,
) -> int:
    """A new order. `pending_id` is the queued post it came from, which is told
    the order's id in the same transaction — see `pending.order_id`."""
    with _db:
        cur = _db.execute(
            "INSERT INTO orders (norm, payload, links, created_at, text_hash, client, text)"
            " VALUES (?,?,?,?,?,?,?)",
            (norm, json.dumps(payload, ensure_ascii=False), json.dumps(links), now(),
             text_hash or None, client, text or None),
        )
        if pending_id is not None:
            _db.execute(
                "UPDATE pending SET order_id = ? WHERE id = ?", (cur.lastrowid, pending_id)
            )
    return int(cur.lastrowid)


def get_order(order_id: int) -> sqlite3.Row | None:
    return _db.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()


def append_link(order_id: int, link: str, source: str = "") -> list[str] | None:
    """Add a repost link to an existing order. None if it was already there.

    The repost's `source`, when it is not the order's own, goes into the
    payload's `also_from`, in the same write: a user who left out where the
    order came from may keep where its repost did, and the bot matches on
    every place an order came from (telegram.reposted)."""
    row = get_order(order_id)
    if row is None:
        return None
    links = json.loads(row["links"])
    if link in links:
        return None
    links.append(link)
    payload = json.loads(row["payload"])
    also = payload.get("also_from")
    also = list(also) if isinstance(also, list) else []
    if source and source != payload.get("source") and source not in also:
        payload["also_from"] = [*also, source]
        _db.execute("UPDATE orders SET links=?, payload=? WHERE id=?",
                    (json.dumps(links), json.dumps(payload, ensure_ascii=False), order_id))
    else:
        _db.execute("UPDATE orders SET links=? WHERE id=?", (json.dumps(links), order_id))
    _db.commit()
    return links


def last_orders(limit: int = 5) -> list[sqlite3.Row]:
    """The newest orders, whole, so the bot can redraw a card that scrolled
    away. Bounded by prune_seen like everything else in this table."""
    return _db.execute(
        "SELECT id, payload, links, text FROM orders ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()


def mark(order_id: int, user_id: int, on: bool, kinds: Iterable[str] = ()) -> bool | None:
    """Set the user's own «Отписал» on an order — or, with `on` False, take it
    back — and count it.

    Counted twice, in one transaction with the mark: as `pitched` under the
    order's own feed on the day the order arrived (the row its `orders` went
    into), one per mark, so a feed whose orders users write to stands out; and
    in the user's own numbers (`user_days`) on the day of the tap, as `kinds`
    (match.counted). Where each count went is written down with the mark and
    read back off it when the mark is taken back, so the very rows it added to
    lose it again, whatever RECAP_TZ or the user's niches say by then.

    None when the order is gone. False when it already was as asked. True when
    it changed.
    """
    row = _db.execute("SELECT payload, created_at FROM orders WHERE id=?",
                      (order_id,)).fetchone()
    if row is None:
        return None
    then = _db.execute("SELECT filed FROM marks WHERE order_id=? AND user_id=?",
                       (order_id, user_id)).fetchone()
    if (then is not None) == on:
        return False
    if on:
        filed = {"source": str(json.loads(row["payload"]).get("source") or ""),
                 "day": day_at(row["created_at"]), "user_day": day(), "kinds": list(kinds)}
    else:
        filed = json.loads(then["filed"])
    n = 1 if on else -1
    with _db:
        if on:
            _db.execute("INSERT INTO marks (order_id, user_id, at, filed) VALUES (?,?,?,?)",
                        (order_id, user_id, now(), json.dumps(filed, ensure_ascii=False)))
        else:
            _db.execute("DELETE FROM marks WHERE order_id=? AND user_id=?", (order_id, user_id))
        # Orders from before the payload named its feed have nowhere to be
        # counted: the card still takes the mark.
        if ":" in str(filed.get("source") or "") and filed.get("day"):
            _db.execute(
                "INSERT INTO stats (day, source, kind, n) VALUES (?,?,'pitched',?)"
                " ON CONFLICT(day, source, kind) DO UPDATE SET n = n + excluded.n",
                (filed["day"], filed["source"], n),
            )
        _bump_user(user_id, filed.get("kinds") or [], n, filed.get("user_day") or day())
    return True


def marked(order_id: int, user_id: int) -> bool:
    """Whether the user marked this order «Отписал»."""
    return _db.execute("SELECT 1 FROM marks WHERE order_id=? AND user_id=?",
                       (order_id, user_id)).fetchone() is not None


def orders_by(author: str, limit: int = 20) -> list[int]:
    """The newest orders still on disk whose post `author` wrote: the cards a
    block or its lifting redraws."""
    return [r["id"] for r in _db.execute(
        "SELECT id FROM orders WHERE json_extract(payload, '$.author.key') = ?"
        " ORDER BY id DESC LIMIT ?", (author, limit),
    )]


# --- blocked authors ---------------------------------------------------------

def block(author: str, entry: dict | None) -> bool:
    """Block `author` (a Post.author_key) — or, with None, lift the block.

    `entry` is {name, by, by_name, at, order_id}. True when it changed; False
    when it already was as asked, and a second block does not take the first
    one's place: who blocked, and when, stays whoever did it first.
    """
    if entry is None:
        cur = _db.execute("DELETE FROM blocked WHERE author = ?", (author,))
    else:
        cur = _db.execute(
            "INSERT OR IGNORE INTO blocked (author, name, by, by_name, at, order_id)"
            " VALUES (?,?,?,?,?,?)",
            (author, entry.get("name"), entry["by"], entry.get("by_name"),
             entry.get("at") or now(), entry.get("order_id")),
        )
    _db.commit()
    return cur.rowcount > 0


def blocked(author: str | None) -> dict | None:
    """The block on `author`, if there is one. None for no author at all, so a
    post nobody can be told apart by is never taken for a blocked one."""
    if not author:
        return None
    row = _db.execute("SELECT * FROM blocked WHERE author = ?", (author,)).fetchone()
    return dict(row) if row else None


def list_blocked() -> list[sqlite3.Row]:
    """Every block, newest first."""
    return _db.execute("SELECT * FROM blocked ORDER BY at DESC, author").fetchall()


# --- sources switched off ----------------------------------------------------

def switch_source(name: str, off: dict | None) -> bool:
    """Switch the source `name` off — `off` is {by, by_name, at} — or, with
    None, back on. True when it changed; False when it already was as asked,
    and a second /off does not take the first one's place: who switched it
    off, and when, stays whoever did it first."""
    if off is None:
        cur = _db.execute("DELETE FROM sources_off WHERE name = ?", (name,))
    else:
        cur = _db.execute(
            "INSERT OR IGNORE INTO sources_off (name, by, by_name, at) VALUES (?,?,?,?)",
            (name, off.get("by"), off.get("by_name"), off.get("at") or now()),
        )
    _db.commit()
    return cur.rowcount > 0


def source_off(name: str) -> dict | None:
    """Who switched `name` off and when, or None while it is on."""
    row = _db.execute("SELECT * FROM sources_off WHERE name = ?", (name,)).fetchone()
    return dict(row) if row else None


def sources_off() -> dict[str, dict]:
    """{name: who switched it off and when}, for every source that is off."""
    return {row["name"]: dict(row)
            for row in _db.execute("SELECT * FROM sources_off ORDER BY name")}


def authors_seen(names: Iterable[str], ids: Iterable[str]) -> list[dict]:
    """Every author the journal saw post under one of `names`, or with one of
    `ids` as their Post.author_id — whole, or a forum's handle without its
    `<forum>/` — case aside as SQLite sets it aside, for ASCII only:
    [{key, names, name, posts, last}], the busiest first.

    What /block finds an author by when no card of theirs is there to press:
    a bot whose every post stage 1 throws out never gets one, and in Telegram
    the key is a sender id nobody knows by heart. As far back as JOURNAL_DAYS,
    and only posts that carry an id: a name alone is no key. An author is
    counted whole, under every name they went by — a bot renames itself —
    and `name` is the one their newest post had.
    """
    names, ids = list(names), list(ids)
    if not names and not ids:
        return []
    named, numbered = ",".join("?" * len(names)) or "NULL", ",".join("?" * len(ids)) or "NULL"
    rows = _db.execute(
        "WITH a AS (SELECT substr(source, 1, instr(source, ':') - 1) || ':'"
        " || json_extract(post, '$.author_id') AS key, json_extract(post, '$.author_id') AS id,"
        " json_extract(post, '$.author') AS name, at FROM journal"
        " WHERE json_extract(post, '$.author_id') IS NOT NULL)"
        " SELECT key, name, COUNT(*) AS posts, MAX(at) AS last FROM a"
        f" WHERE key IN (SELECT key FROM a WHERE name COLLATE NOCASE IN ({named})"
        f" OR id COLLATE NOCASE IN ({numbered})"
        f" OR substr(id, instr(id, '/') + 1) COLLATE NOCASE IN ({numbered}))"
        " GROUP BY key, name",
        (*names, *ids, *ids),
    )
    authors: dict[str, dict] = {}
    for r in rows:
        a = authors.setdefault(r["key"], {"key": r["key"], "names": [], "name": None,
                                          "posts": 0, "last": -1})
        a["names"].append(r["name"])
        a["posts"] += r["posts"]
        if r["last"] > a["last"]:
            a["name"], a["last"] = r["name"], r["last"]
    return sorted(authors.values(), key=lambda a: (-a["posts"], -a["last"]))


def record_delivery(order_id: int, chat_id: int, thread_id: int, message_id: int,
                    kinds: Iterable[str] = (), outbox_id: int | None = None,
                    also: Iterable[str] = ()) -> None:
    """A card that reached a chat, and — for a user's DM — what it counts as
    in their own numbers (match.counted), in one transaction with taking it
    off the outbox (`outbox_id`), so it is neither sent twice nor counted
    twice. `also` are counters of everyone's it adds to for the day (GLOBAL):
    how long it took (lag_kind)."""
    with _db:
        _db.execute(
            "INSERT OR REPLACE INTO deliveries VALUES (?,?,?,?)",
            (order_id, chat_id, thread_id, message_id),
        )
        _bump_user(chat_id, kinds)
        for kind in also:
            _count(GLOBAL, kind)
        if outbox_id is not None:
            _db.execute("DELETE FROM outbox WHERE id = ?", (outbox_id,))


def delivered(order_id: int, chat_id: int) -> bool:
    return _db.execute("SELECT 1 FROM deliveries WHERE order_id = ? AND chat_id = ?",
                       (order_id, chat_id)).fetchone() is not None


# --- outbox ------------------------------------------------------------------

# Priorities in the outbox: lower goes first. Cards always; anything sent to
# many users at once that is not a card (M5's broadcast) only in the room the
# cards leave.
OUTBOX_CARD = 0
OUTBOX_BULK = 9


def outbox_add(chat_ids: Iterable[int], *, batch: str, priority: int = OUTBOX_CARD,
               order_id: int | None = None, body: dict | None = None) -> int:
    """Owe each of `chat_ids` a message, in one transaction: the card of
    `order_id`, or `body` ({"text": html}). A card is owed once per chat and
    never to a chat it reached already. `batch` is what takes turns with the
    other batches of its priority — an order's cards, one user's sample, one
    broadcast. How many rows were added; the sender is woken by the caller."""
    at = time.time()
    with _db:
        if order_id is None:
            cur = _db.executemany(
                "INSERT INTO outbox (chat_id, priority, batch, body, at) VALUES (?,?,?,?,?)",
                [(c, priority, batch, json.dumps(body or {}, ensure_ascii=False), at)
                 for c in chat_ids])
        else:
            cur = _db.executemany(
                "INSERT OR IGNORE INTO outbox (chat_id, priority, batch, order_id, at)"
                " SELECT ?,?,?,?,? WHERE NOT EXISTS"
                " (SELECT 1 FROM deliveries WHERE order_id = ? AND chat_id = ?)",
                [(c, priority, batch, order_id, at, order_id, c) for c in chat_ids])
    return max(cur.rowcount, 0)


def outbox_due(at: float, limit: int, skip: Iterable[int] = ()) -> list[sqlite3.Row]:
    """The next rows to send at `at`, in the order they go: by priority, then
    a turn for every batch — the first card of each order, then the second of
    each — so a new order's cards start at once, and do not wait behind the
    five hundred of the one before. `skip`: rows being sent right now.

    One row per chat, its own next: a chat takes one message a second, and
    every order queues its readers in the same order, so a page of every
    order's first turns would be a few chats owed many cards each — a hundred
    orders queued, two chats a page, and two messages a second instead of
    twenty-five. A chat whose next row is in the air has none here."""
    skip = set(skip)
    rows = _db.execute(
        "SELECT * FROM (SELECT t.*, ROW_NUMBER() OVER"
        " (PARTITION BY chat_id ORDER BY priority, turn, id) next FROM"
        " (SELECT o.*, ROW_NUMBER() OVER (PARTITION BY batch ORDER BY id) turn"
        " FROM outbox o WHERE lost = 0 AND not_before <= ?) t) WHERE next = 1"
        " ORDER BY priority, turn, id LIMIT ?", (at, limit + len(skip))).fetchall()
    return [row for row in rows if row["id"] not in skip][:limit]


def outbox_next(after: float) -> float | None:
    """When the first row not due at `after` comes due."""
    row = _db.execute("SELECT MIN(not_before) FROM outbox WHERE lost = 0 AND not_before > ?",
                      (after,)).fetchone()
    return row[0]


def outbox_waiting() -> int:
    """Rows still to send, due or not."""
    return _db.execute("SELECT COUNT(*) FROM outbox WHERE lost = 0").fetchone()[0]


def outbox_depth() -> dict[str, float]:
    """What /status says of the queue: rows waiting, the cards and the bulk
    messages (a broadcast) among them, and when the oldest was queued (0 with
    none)."""
    row = _db.execute(
        "SELECT COUNT(*) n, COUNT(order_id) cards, TOTAL(priority >= ?) bulk, MIN(at) oldest"
        " FROM outbox WHERE lost = 0", (OUTBOX_BULK,)).fetchone()
    return {"waiting": row["n"], "cards": row["cards"], "bulk": int(row["bulk"]),
            "oldest": row["oldest"] or 0}


# The batch of a broadcast's rows: `broadcast:<id in broadcasts>`.
BROADCAST = "broadcast:"
# What becomes of a row of a broadcast, as `broadcasts` counts it.
_TALLIES = frozenset({"sent", "skipped", "lost"})


def _tally(batches: Iterable[str], what: str) -> None:
    """Count rows that left the outbox — or were given up on — under the
    broadcasts they belong to. Part of the caller's transaction."""
    if what not in _TALLIES:
        raise ValueError(f"{what!r} is not a broadcast's count")
    counts = Counter(b for b in batches if b.startswith(BROADCAST)
                     and b.removeprefix(BROADCAST).isdigit())
    for batch, n in counts.items():
        _db.execute(f"UPDATE broadcasts SET {what} = {what} + ? WHERE id = ?",
                    (n, int(batch.removeprefix(BROADCAST))))


def outbox_done(row_id: int) -> None:
    """A row sent: gone, and counted if it was a broadcast's. Nothing for a
    card, which record_delivery took off."""
    with _db:
        row = _db.execute("SELECT batch FROM outbox WHERE id = ?", (row_id,)).fetchone()
        if row is None:
            return
        _db.execute("DELETE FROM outbox WHERE id = ?", (row_id,))
        _tally([row["batch"]], "sent")


def outbox_retry(row_id: int, not_before: float, error: str, tried: bool = True) -> None:
    """A row to try again at `not_before`; `tried` False for a wait Telegram
    asked for, which is no failed try."""
    with _db:
        _db.execute("UPDATE outbox SET tries = tries + ?, not_before = ?, error = ? WHERE id = ?",
                    (int(tried), not_before, error[:300], row_id))


def outbox_skip(chat_id: int, row_id: int | None = None) -> int:
    """Rows nobody is to be sent any more — `row_id` alone, or with None
    every row of `chat_id`, a reader who blocked the bot — dropped and counted
    `delivery:skipped`: never sent, and not lost either. How many."""
    where, params = (("chat_id = ? AND lost = 0", (chat_id,)) if row_id is None
                     else ("id = ?", (row_id,)))
    with _db:
        batches = [r[0] for r in _db.execute(f"SELECT batch FROM outbox WHERE {where}", params)]
        n = _db.execute(f"DELETE FROM outbox WHERE {where}", params).rowcount
        if n:
            _count(GLOBAL, "delivery:skipped", n)
            _tally(batches, "skipped")
    return n


def outbox_lost(row_id: int, error: str) -> bool:
    """A row given up on, kept as `lost` and counted in one transaction:
    `delivery:lost` for every message, and for a card `undelivered` under
    its order's feed — the loss /status and /stats show — or a broadcast's
    `lost`. True when it is the first given up on of its order (a card) or of
    its batch (any other message) still on disk: what the admins are told of
    once, restart or not, however many readers it fails for."""
    with _db:
        row = _db.execute(
            "SELECT o.order_id, o.batch, json_extract(r.payload, '$.source') source"
            " FROM outbox o LEFT JOIN orders r ON r.id = o.order_id"
            " WHERE o.id = ? AND o.lost = 0", (row_id,)).fetchone()
        if row is None:
            return False
        same = (("order_id = ?", row["order_id"]) if row["order_id"] is not None
                else ("order_id IS NULL AND batch = ?", row["batch"]))
        first = _db.execute(f"SELECT 1 FROM outbox WHERE lost = 1 AND {same[0]} LIMIT 1",
                            (same[1],)).fetchone() is None
        _db.execute("UPDATE outbox SET lost = 1, error = ? WHERE id = ?", (error[:300], row_id))
        _count(GLOBAL, "delivery:lost")
        if row["order_id"] is not None and ":" in str(row["source"] or ""):
            _count(row["source"], "undelivered")
        _tally([row["batch"]], "lost")
    return first


# --- broadcasts --------------------------------------------------------------

def broadcast_draft(by: int, text: str) -> int:
    """A broadcast written and not sent: its id, for the preview's buttons."""
    with _db:
        return _db.execute("INSERT INTO broadcasts (by, text, at) VALUES (?,?,?)",
                           (by, text, now())).lastrowid


def broadcast(broadcast_id: int) -> sqlite3.Row | None:
    return _db.execute("SELECT * FROM broadcasts WHERE id = ?", (broadcast_id,)).fetchone()


def broadcast_send(broadcast_id: int, chat_ids: Iterable[int]) -> int | None:
    """«Отправить»: a draft queued for each of `chat_ids` at OUTBOX_BULK, in
    the transaction that marks it sending — a tap pressed twice, or after a
    restart, queues it once. How many rows were queued; with none it is done
    at once. None when it was no longer a draft."""
    at = now()
    with _db:
        row = _db.execute("SELECT text FROM broadcasts WHERE id = ? AND state = 'draft'",
                          (broadcast_id,)).fetchone()
        if row is None:
            return None
        body = json.dumps({"text": row["text"]}, ensure_ascii=False)
        batch = f"{BROADCAST}{broadcast_id}"
        queued = max(_db.executemany(
            "INSERT INTO outbox (chat_id, priority, batch, body, at) VALUES (?,?,?,?,?)",
            [(c, OUTBOX_BULK, batch, body, time.time()) for c in chat_ids]).rowcount, 0)
        _db.execute(
            "UPDATE broadcasts SET state = ?, sent_at = ?, done_at = ?, queued = ? WHERE id = ?",
            ("sending" if queued else "done", at, None if queued else at, queued, broadcast_id))
    return queued


def broadcast_cancel(broadcast_id: int) -> bool:
    """«Отмена»: True when it was a draft, and is cancelled now."""
    cur = _db.execute("UPDATE broadcasts SET state = 'cancelled' WHERE id = ? AND state = 'draft'",
                      (broadcast_id,))
    _db.commit()
    return cur.rowcount > 0


def broadcasts_sending() -> list[sqlite3.Row]:
    return _db.execute("SELECT * FROM broadcasts WHERE state = 'sending' ORDER BY id").fetchall()


def broadcasts_drained() -> list[sqlite3.Row]:
    """The broadcasts being sent that have nothing left to send — every row
    sent, skipped or given up on: their report is owed. Still `sending` until
    broadcast_reported says it went, so a report that fails, or a restart
    before it went, is tried again."""
    return _db.execute(
        "SELECT * FROM broadcasts b WHERE state = 'sending' AND NOT EXISTS"
        " (SELECT 1 FROM outbox WHERE batch = ? || b.id AND lost = 0) ORDER BY id",
        (BROADCAST,)).fetchall()


def broadcast_reported(broadcast_id: int) -> bool:
    """A drained broadcast's report went: it is done. True once."""
    cur = _db.execute("UPDATE broadcasts SET state = 'done', done_at = ?"
                      " WHERE id = ? AND state = 'sending'", (now(), broadcast_id))
    _db.commit()
    return cur.rowcount > 0


def reach(order_id: int) -> dict[str, int]:
    """Where an order's card went: the users who have it, the ones still to
    be sent it, and the ones it was given up on."""
    sent = _db.execute("SELECT COUNT(*) FROM deliveries WHERE order_id = ? AND chat_id > 0",
                       (order_id,)).fetchone()[0]
    queued, lost = _db.execute(
        "SELECT COALESCE(SUM(lost = 0), 0), COALESCE(SUM(lost = 1), 0) FROM outbox"
        " WHERE order_id = ?", (order_id,)).fetchone()
    return {"sent": sent, "queued": queued, "lost": lost}


def list_deliveries(order_id: int) -> list[sqlite3.Row]:
    return _db.execute("SELECT * FROM deliveries WHERE order_id=?", (order_id,)).fetchall()


# --- stats -------------------------------------------------------------------

def day(offset: int = 0) -> str:
    """Bucket key. offset=-1 is yesterday, in the configured timezone."""
    return (datetime.now(config.tz()) + timedelta(days=offset)).strftime("%Y-%m-%d")


def day_at(at: float) -> str:
    """The bucket key of a moment, in the configured timezone."""
    return datetime.fromtimestamp(at, config.tz()).strftime("%Y-%m-%d")


def day_span(first_day: str, last_day: str) -> tuple[float, float]:
    """The moments an inclusive range of bucket keys begins and ends,
    [start, end), in the configured timezone: what a timestamp is held
    against to fall on one of those days."""
    tz = config.tz()
    first = datetime.strptime(first_day, "%Y-%m-%d").replace(tzinfo=tz)
    after = datetime.strptime(last_day, "%Y-%m-%d").replace(tzinfo=tz) + timedelta(days=1)
    return first.timestamp(), after.timestamp()


def bump(source: str, kind: str, n: int = 1) -> None:
    _count(source, kind, n)
    _db.commit()


def _count(source: str, kind: str, n: int = 1) -> None:
    """bump() inside the caller's transaction: no commit here."""
    _db.execute(
        "INSERT INTO stats (day, source, kind, n) VALUES (?,?,?,?)"
        " ON CONFLICT(day, source, kind) DO UPDATE SET n = n + excluded.n",
        (day(), source, kind, n),
    )


def bump_many(kind: str, counts: dict[str, int]) -> None:
    """One statement for a whole batch, which spans many sources at once."""
    if not counts:
        return
    today = day()
    _db.executemany(
        "INSERT INTO stats (day, source, kind, n) VALUES (?,?,?,?)"
        " ON CONFLICT(day, source, kind) DO UPDATE SET n = n + excluded.n",
        [(today, source, kind, n) for source, n in counts.items()],
    )
    _db.commit()


def bump_platform(platform: str, kind: str, n: int = 1) -> None:
    """A counter that belongs to a platform as a whole rather than to one feed.

    Polls, failed requests, mailbox cycles: a Reddit poll covers every subreddit
    at once and a failed IMAP login belongs to no forum, so there is no feed to
    file them under. They share the `stats` table with the feeds — the key is
    the bare platform name, with no colon — and every per-feed report leaves
    them out; platform_stats() is the one that reads them.
    """
    if not platform or ":" in platform:
        raise ValueError(f"{platform!r} is not a platform name")
    bump(platform, kind, n)


# A feed key always carries its platform in front of a colon. Rows without one
# are a platform's own counters or GLOBAL's bookkeeping, and are not traffic.
_FEEDS_ONLY = "instr(source, ':') > 0"


def stats_between(first_day: str, last_day: str) -> dict[str, dict[str, int]]:
    """{source: {kind: n}} over an inclusive day range, feeds only. GLOBAL and
    the platform-wide counters are excluded — neither is one feed's traffic."""
    out: dict[str, dict[str, int]] = {}
    rows = _db.execute(
        "SELECT source, kind, SUM(n) n FROM stats"
        f" WHERE day BETWEEN ? AND ? AND {_FEEDS_ONLY} GROUP BY source, kind",
        (first_day, last_day),
    )
    for row in rows:
        out.setdefault(row["source"], {})[row["kind"]] = int(row["n"])
    return out


def platform_stats(first_day: str, last_day: str) -> dict[str, dict[str, int]]:
    """{platform: {kind: n}}: what bump_platform() wrote over an inclusive range."""
    out: dict[str, dict[str, int]] = {}
    rows = _db.execute(
        "SELECT source, kind, SUM(n) n FROM stats"
        f" WHERE day BETWEEN ? AND ? AND source != ? AND NOT {_FEEDS_ONLY}"
        " GROUP BY source, kind",
        (first_day, last_day, GLOBAL),
    )
    for row in rows:
        out.setdefault(row["source"], {})[row["kind"]] = int(row["n"])
    return out


def llm_stats(first_day: str, last_day: str) -> dict[str, int]:
    """{kind: n}: what the models were asked over an inclusive range, from
    core.llm._count — `llm:<model>` answers, `llm-tok:<model>` tokens, and
    `llm-reserve`, the answers the last model of a chain gave."""
    rows = _db.execute(
        "SELECT kind, SUM(n) n FROM stats WHERE day BETWEEN ? AND ? AND source = ?"
        " AND (kind LIKE 'llm:%' OR kind LIKE 'llm-%') GROUP BY kind",
        (first_day, last_day, GLOBAL),
    )
    return {row["kind"]: int(row["n"]) for row in rows}


def stats_by_day(first_day: str, last_day: str, sources: list[str] | None = None) -> dict:
    """{day: {kind: n}} over an inclusive range, optionally for a few feeds only.

    The same rows stats_between reads, folded the other way: one sum per week
    hides the day a source died, because the days it was alive cover for it.
    """
    out: dict[str, dict[str, int]] = {}
    if sources is not None and not sources:
        return out  # `IN ()` is not valid SQL, and the answer is empty anyway
    sql = ("SELECT day, kind, SUM(n) n FROM stats"
           f" WHERE day BETWEEN ? AND ? AND {_FEEDS_ONLY}")
    args: list = [first_day, last_day]
    if sources is not None:
        sql += f" AND source IN ({','.join('?' * len(sources))})"
        args += sources
    for row in _db.execute(sql + " GROUP BY day, kind", args):
        out.setdefault(row["day"], {})[row["kind"]] = int(row["n"])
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


# --- the journal -------------------------------------------------------------

def _journal_on() -> bool:
    return cfg.journal_days > 0


def journal_open(source: str, external_id: str, post: str) -> None:
    """A post entering the queue: a fresh row, whatever an earlier pass left.

    A post can come round again — its claim expired, or replay.py reading the
    same capture once more — and the row then describes this pass only.
    """
    if not _journal_on():
        return
    t = now()
    _db.execute(
        "INSERT INTO journal (source, external_id, at, updated, outcome, post)"
        " VALUES (?,?,?,?, 'queued', ?)"
        " ON CONFLICT(source, external_id) DO UPDATE SET at = excluded.at,"
        " updated = excluded.updated, outcome = 'queued', post = excluded.post,"
        " reason = NULL, note = NULL, stage1 = NULL, stage2 = NULL, order_id = NULL,"
        " dup = NULL, tries = 0, score = NULL, reply = NULL, card = NULL",
        (source, external_id, t, t, post),
    )
    _db.commit()


def journal(source: str, external_id: str, outcome: str | None = None, *,
            post_if_new: str | None = None, **fields) -> None:
    """Record what became of a post: `outcome`, and only the fields named.

    A field left out keeps what an earlier stage wrote, so stage 2 does not
    erase what stage 1 said. A post with no row — queued before the journal
    existed, or by a version that did not write one — gets one here, with
    `post_if_new` as its text.
    """
    if not _journal_on():
        return
    if outcome is not None and outcome not in JOURNAL_OUTCOMES:
        raise ValueError(f"{outcome!r} is not a journal outcome")
    if unknown := set(fields) - _JOURNAL_FIELDS:
        raise ValueError(f"not journal fields: {', '.join(sorted(unknown))}")
    values = {k: json.dumps(v, ensure_ascii=False, default=str)
              if k in _JOURNAL_JSON and v is not None else v for k, v in fields.items()}
    if outcome is not None:
        values["outcome"] = outcome
    values["updated"] = now()
    sets = ", ".join(f"{k} = ?" for k in values)
    cur = _db.execute(f"UPDATE journal SET {sets} WHERE source = ? AND external_id = ?",
                      [*values.values(), source, external_id])
    if cur.rowcount == 0:
        values.setdefault("outcome", "queued")
        values.setdefault("post", post_if_new)
        values["at"] = values["updated"]
        _db.execute(
            f"INSERT INTO journal (source, external_id, {', '.join(values)})"
            f" VALUES (?,?,{','.join('?' * len(values))})"
            " ON CONFLICT(source, external_id) DO NOTHING",
            [source, external_id, *values.values()],
        )
    _db.commit()


def journal_skip(source: str, external_id: str, post: str, reason: str,
                 note: str | None = None) -> None:
    """A post a source turned away before the queue. Written once, and never
    over a row that says more, nor for a post the claim ledger shows was read:
    one read when it was new and seen as old a poll later — its row swept, or
    never written by a version before the journal — is no post nobody read."""
    if not _journal_on():
        return
    t = now()
    _db.execute(
        "INSERT INTO journal (source, external_id, at, updated, outcome, reason, note, post)"
        " SELECT ?,?,?,?, 'skipped', ?,?,?"
        " WHERE NOT EXISTS (SELECT 1 FROM seen WHERE source = ? AND external_id = ?)"
        " ON CONFLICT(source, external_id) DO NOTHING",
        (source, external_id, t, t, reason, note, post, source, external_id),
    )
    _db.commit()


def journal_given_up(source: str, external_id: str, fails: int) -> None:
    journal(source, external_id, "gave_up", note=f"a week in the queue, {fails} tries"
            " without a verdict")


def remember_prompt(version: str, text: str) -> None:
    """The text of a prompt version, the first time it is answered under."""
    _db.execute("INSERT OR IGNORE INTO prompts (version, text, at) VALUES (?,?,?)",
                (version, text, now()))
    _db.commit()


def journal_row(source: str, external_id: str) -> sqlite3.Row | None:
    return _db.execute(
        "SELECT * FROM journal WHERE source = ? AND external_id = ?", (source, external_id)
    ).fetchone()


def claim_recap(recap_day: str) -> bool:
    """True if this day's recap has not been sent yet. Atomic, so a restart
    inside the recap hour cannot send it twice."""
    cur = _db.execute(
        "INSERT OR IGNORE INTO stats (day, source, kind, n) VALUES (?,?,'recap',1)",
        (recap_day, GLOBAL),
    )
    _db.commit()
    return cur.rowcount > 0
