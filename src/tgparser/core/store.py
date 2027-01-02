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
import secrets
import sqlite3
import time
from collections import Counter
from collections.abc import Callable, Collection, Iterable
from datetime import datetime, timedelta

from . import config, users
from . import niches as catalog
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
    settings  TEXT NOT NULL DEFAULT '{}',  -- json: users.Settings, before profiles;
                                           -- moved into `profiles` and emptied
    set_up    INTEGER NOT NULL DEFAULT 0,  -- finished setup; nothing is sent before
    reached   INTEGER NOT NULL DEFAULT 0,  -- the furthest setup step seen (users.STEPS)
    paused    INTEGER NOT NULL DEFAULT 0,
    stopped   INTEGER NOT NULL DEFAULT 0,
    banned    INTEGER NOT NULL DEFAULT 0,
    reachable INTEGER NOT NULL DEFAULT 1,  -- 0: Telegram said they blocked the bot
    plan      TEXT NOT NULL DEFAULT 'free',
    legacy    INTEGER NOT NULL DEFAULT 0,  -- carried over from `subscribers`
    invited   INTEGER,                     -- invited to set up, or came on their own
    paid_until INTEGER,                    -- when the plan ends; NULL: free, or no end
    reminded  INTEGER,                     -- the paid_until its last reminder was for
    lang      TEXT NOT NULL DEFAULT 'ru',  -- the language the bot writes to them in
    given     INTEGER,                     -- the paid_until /plan last set (plan_source)
    next_plan TEXT,                        -- paid on the trial, starts when it ends (users.waits)
    next_term INTEGER NOT NULL DEFAULT 0   -- its seconds
);

-- What each user wants sent, a row a profile (users.py): a section, a niche
-- and the filters. The oldest first; a plan matches as many as it allows.
CREATE TABLE IF NOT EXISTS profiles (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id  INTEGER NOT NULL,
    settings TEXT NOT NULL DEFAULT '{}',   -- json: users.Settings
    at       INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS profiles_user ON profiles (user_id, id);

-- The groups whose feed is paid for (the Team plan, docs/billing.md): one
-- row a group, made when its first payment is settled, and bound to its chat
-- when the bot is added by the one-time link that payment gave the owner.
-- `id` is what buttons and payments name it by, since a chat's id changes
-- when Telegram makes it a supergroup. Its profiles are rows of `profiles`
-- under its chat id, and its numbers rows of `user_days` the same way.
CREATE TABLE IF NOT EXISTS groups (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id    INTEGER UNIQUE,                  -- NULL until the bot is added by the link
    owner      INTEGER NOT NULL,                -- the user who pays for it
    title      TEXT,                            -- as Telegram last showed it
    token      TEXT UNIQUE,                     -- the link's one-time token; NULL once used
    plan       TEXT NOT NULL DEFAULT 'free',
    paid_until INTEGER,
    reminded   INTEGER,                         -- the paid_until its last reminder was for
    at         INTEGER NOT NULL,                -- first paid for
    bound      INTEGER,                         -- when the link was used
    present    INTEGER NOT NULL DEFAULT 1,      -- 0: the bot was removed from the group
    can_post   INTEGER NOT NULL DEFAULT 1,      -- 0: it may not write there
    forum      INTEGER NOT NULL DEFAULT 0,      -- 1: the chat has topics, as last seen
    thread     INTEGER,                         -- the topic the feed goes to; NULL: General
    thread_name TEXT                            -- that topic's name, as /here saw it
);
CREATE INDEX IF NOT EXISTS groups_owner ON groups (owner);

-- «Беру» on a group's card: who took the order, a row per card and group,
-- so the first tap holds it (PRIMARY KEY) and a second finds it taken. The
-- one who took it lets it go by deleting the row. Pruned with the orders.
CREATE TABLE IF NOT EXISTS takes (
    chat_id  INTEGER NOT NULL,
    order_id INTEGER NOT NULL,
    user_id  INTEGER NOT NULL,
    name     TEXT,                  -- the name the card shows
    at       INTEGER NOT NULL,
    PRIMARY KEY (chat_id, order_id)
) WITHOUT ROWID;

-- Every invoice a user opened for a plan (delivery/billing.py), and what
-- became of it. `open` until the provider says paid — then `paid`, and the
-- plan is extended in the same transaction, once — or that it never will be
-- (`failed`, `expired`); an `expired` one is read again for a while, since a
-- payment confirmed after its invoice ran out still turns it paid. A group's plan (users.Allows.group) is paid for the
-- group `group_id` names, or with NULL for a new one, which the payment makes
-- and writes in. An invoice in Telegram Stars has `stars`, and once paid the
-- `charge` Telegram names the payment by, which a refund needs: `refunded`
-- when its Stars went back.
CREATE TABLE IF NOT EXISTS payments (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id  INTEGER NOT NULL,
    group_id INTEGER,
    plan     TEXT NOT NULL,
    months   INTEGER NOT NULL,             -- users.TERMS' key: 0 is a week
    usd      INTEGER NOT NULL,
    invoice  TEXT,                         -- the provider's id of it
    url      TEXT,                         -- where it is paid
    status   TEXT NOT NULL DEFAULT 'open', -- open | paid | failed | expired | refunded
    detail   TEXT,                         -- the provider's last word on it
    at       INTEGER NOT NULL,             -- opened
    done     INTEGER,                      -- paid, or given up on
    stars    INTEGER,                      -- its sum in Telegram Stars; NULL in crypto
    charge   TEXT,                         -- Telegram's id of the Stars paid on it
    promo    TEXT                          -- the promo code its sum is with
);
CREATE INDEX IF NOT EXISTS payments_open ON payments (status);

-- The promo codes (users.PromoCode). Who spent one is read from `payments`,
-- never counted here; who applied one and has not bought yet, from
-- `users.promo`.
CREATE TABLE IF NOT EXISTS promo_codes (
    code    TEXT PRIMARY KEY,
    percent INTEGER NOT NULL,
    uses    INTEGER NOT NULL,
    until   INTEGER NOT NULL,
    at      INTEGER NOT NULL
) WITHOUT ROWID;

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
-- The owner's numbers (/stats, the recap, /users) read everyone's rows over a
-- few days. The key starts with the user, so without this every such read
-- walked the whole table, which only grows; with `n` in it they never touch
-- the table at all. Built once, on the first start that has it.
CREATE INDEX IF NOT EXISTS user_days_day ON user_days (day, kind, user_id, n);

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

-- A feed's country, set by an admin with /geo or, with no `by`, learned from
-- the feed's own posts (pipeline.learn_country); '' is an admin's "none, and
-- do not learn one". What a post from it that names no country of its own is
-- taken to be from (pipeline._feed_country). For a feed whose posts all are
-- from one country — r/daily_techjobs_india — and whose posts say so no more
-- than "Hiring a Python dev, DM me" does: the model reads the text alone.
-- Keyed by Post.source, so any platform's feed can have one; never pruned,
-- and kept when the feed is removed, as /list shows it.
CREATE TABLE IF NOT EXISTS feed_countries (
    source   TEXT PRIMARY KEY,
    country  TEXT NOT NULL,      -- ISO 3166-1 alpha-2, or ''
    by       INTEGER,            -- who set it: a Telegram user id; null: learned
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
        ("users", "paid_until", "INTEGER"),
        ("users", "reminded", "INTEGER"),
        ("users", "lang", "TEXT NOT NULL DEFAULT 'ru'"),
        ("users", "given", "INTEGER"),
        ("users", "next_plan", "TEXT"),
        ("users", "next_term", "INTEGER NOT NULL DEFAULT 0"),
        ("payments", "group_id", "INTEGER"),
        ("payments", "stars", "INTEGER"),
        ("payments", "charge", "TEXT"),
        ("payments", "promo", "TEXT"),
        ("users", "promo", "TEXT"),
        ("groups", "forum", "INTEGER NOT NULL DEFAULT 0"),
        ("groups", "thread", "INTEGER"),
        ("groups", "thread_name", "TEXT"),
    ):
        if column not in _columns(table):
            _db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
    # After the migration, not in SCHEMA: an index cannot be declared on a column
    # an already-existing table has only just grown.
    _db.execute("CREATE INDEX IF NOT EXISTS orders_recent ON orders (created_at)")
    _db.execute("CREATE INDEX IF NOT EXISTS orders_hash ON orders (text_hash)")
    _db.commit()
    _carry_over_subscribers()
    _settings_to_profiles()
    _split_subs()
    return _db


def _settings_to_profiles() -> None:
    """The settings each user had before profiles become their first
    profile, whole — both sections and every niche, if that is what they
    chose: the matching takes it as it is, and the screens narrow it when it
    is changed. Only for a user with no profile yet, so it is moved once;
    the column itself is left as it was, for a rollback to the version
    before to find (with the settings of that day)."""
    with _db:
        cur = _db.execute(
            "INSERT INTO profiles (user_id, settings, at) SELECT user_id, settings, joined"
            " FROM users WHERE settings NOT IN ('', '{}')"
            " AND user_id NOT IN (SELECT user_id FROM profiles) ORDER BY user_id")
    if cur.rowcount > 0:
        log.info("%d user(s)' settings moved into their first profile", cur.rowcount)


def _split_subs() -> None:
    """A profile narrowed to sub-niches the catalog has since cut finer takes
    the new ones too (niches.SPLIT), so nobody loses a card to a finer list:
    whoever picked "scraping and data" gets data engineering as before. Once
    a database, marked by its user_version: a new one the user turns off
    afterwards stays off."""
    if _db.execute("PRAGMA user_version").fetchone()[0] >= 1:
        return
    moved = 0
    with _db:
        for row in _db.execute("SELECT id, settings FROM profiles").fetchall():
            s = users.Settings.from_json(row["settings"])
            before = s.to_json()
            for niche, subs in s.niches.items():
                if subs != users.ALL:
                    new = [n for old in subs for n in catalog.SPLIT.get(old, ())]
                    s.niches[niche] = list(dict.fromkeys([*subs, *new]))
            if s.to_json() != before:
                _db.execute("UPDATE profiles SET settings=? WHERE id=?", (s.to_json(), row["id"]))
                moved += 1
        _db.execute("PRAGMA user_version = 1")
    if moved:
        log.info("%d profile(s) given the sub-niches cut out of theirs", moved)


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
    # Orders have to outlive both dedup windows, or a repost that lands just
    # inside one would find nothing left to collapse into.
    keep = max(max_age, cfg.dedup_window, cfg.dedup_hash_window)
    orders = _db.execute("DELETE FROM orders WHERE created_at < ?", (now() - keep,)).rowcount
    sent = _db.execute(
        "DELETE FROM deliveries WHERE order_id NOT IN (SELECT id FROM orders)"
    ).rowcount
    # A mark lives as long as its order: its counts stay, like every counter.
    _db.execute("DELETE FROM marks WHERE order_id NOT IN (SELECT id FROM orders)")
    _db.execute("DELETE FROM takes WHERE order_id NOT IN (SELECT id FROM orders)")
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

def _user(row: sqlite3.Row, profiles: list[tuple[int, users.Settings]] | None = None
          ) -> users.User:
    if profiles is None:
        profiles = _profiles([row["user_id"]]).get(row["user_id"], [])
    first, settings = profiles[0] if profiles else (0, users.Settings())
    return users.User(
        id=row["user_id"], name=row["name"], username=row["username"],
        joined=row["joined"], active=row["active"],
        settings=settings, profile=first, profiles=profiles,
        set_up=bool(row["set_up"]), reached=row["reached"], paused=bool(row["paused"]),
        stopped=bool(row["stopped"]), banned=bool(row["banned"]),
        reachable=bool(row["reachable"]), plan=row["plan"], paid_until=row["paid_until"],
        next_plan=row["next_plan"], next_term=row["next_term"],
        legacy=bool(row["legacy"]), invited=row["invited"], lang=row["lang"],
    )


# The readers' profiles as active_users last parsed them, by profile id: (the
# text they were read from, the settings). Every order's fan-out reads every
# reader, and parsing each profile afresh was two thirds of it — a third of a
# second a post at 10k users, on the loop that sends the cards. A profile
# whose text is what it was is not parsed again; one saved since is, and one
# no longer read is forgotten. The settings are the same objects from one
# read to the next, so what active_users returns is read, never changed in
# place: whatever changes a user's settings reads them with user().
_parsed: dict[int, tuple[str, users.Settings]] = {}


def _profiles(user_ids: list[int], reuse: bool = False
              ) -> dict[int, list[tuple[int, users.Settings]]]:
    """{user id: [(profile id, settings), ...]} for these users, the oldest
    profile first — one query for any number of them. With `reuse`, the
    readers' own (_parsed)."""
    global _parsed
    out: dict[int, list[tuple[int, users.Settings]]] = {}
    parsed: dict[int, tuple[str, users.Settings]] = {}
    for r in _db.execute(
            "SELECT id, user_id, settings FROM profiles WHERE user_id IN"
            " (SELECT value FROM json_each(?)) ORDER BY id", (json.dumps(user_ids),)):
        text = r["settings"]
        if reuse and (last := _parsed.get(r["id"])) and last[0] == text:
            settings = last[1]
        else:
            settings = users.Settings.from_json(text)
        if reuse:
            parsed[r["id"]] = (text, settings)
        out.setdefault(r["user_id"], []).append((r["id"], settings))
    if reuse:
        _parsed = parsed
    return out


def _users(rows: list[sqlite3.Row], reuse: bool = False) -> list[users.User]:
    """Users of many rows, their profiles read at once (with `reuse`, as
    _profiles)."""
    found = _profiles([r["user_id"] for r in rows], reuse)
    return [_user(r, found.get(r["user_id"], [])) for r in rows]


def user(user_id: int) -> users.User | None:
    row = _db.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
    return _user(row) if row else None


def seen_user(user_id: int, name: str | None = None,
              username: str | None = None, in_dm: bool = True) -> users.User | None:
    """Someone already a user did something: when, under what name, and that
    Telegram can reach them again — a message from them is the proof. A legacy
    user who came back on their own needs no invitation. None for someone who
    never pressed /start: a command alone makes nobody a user. Something done
    in a group (`in_dm` False) — «Беру» on its card — proves nothing of their
    DM, which they may have blocked, and leaves `reachable` as it is."""
    at = now()
    with _db:
        cur = _db.execute(
            "UPDATE users SET active = ?, reachable = CASE WHEN ? THEN 1 ELSE reachable END,"
            " invited = IFNULL(invited, ?),"
            " name = IFNULL(?, name), username = IFNULL(?, username) WHERE user_id = ?",
            (at, int(in_dm), at, name, username, user_id),
        )
        if cur.rowcount:
            # A row a day for whoever used the bot: `active` keeps only the
            # last moment, and the owner's "active this week" asks of a range.
            _db.execute("INSERT OR IGNORE INTO user_days (user_id, day, kind, n)"
                        " VALUES (?, ?, 'used', 1)", (user_id, day_at(at)))
    return user(user_id)


def join(user_id: int, name: str | None = None, username: str | None = None,
         lang: str = users.DEFAULT_LANG) -> users.User:
    """/start: the user, made if they are new — written to in `lang` then,
    until they pick another."""
    at = now()
    _db.execute(
        "INSERT OR IGNORE INTO users (user_id, name, username, joined, active, plan, lang)"
        " VALUES (?,?,?,?,?,?,?)",
        (user_id, name, username, at, at, users.DEFAULT_PLAN, lang),
    )
    return seen_user(user_id, name, username)  # type: ignore[return-value]


def lang(user_id: int, chat_id: int = 0, new: str = users.DEFAULT_LANG) -> str:
    """The language whoever did something is answered in: their own; for
    someone who never pressed /start, the language of the group it was done
    in — its owner's; and `new` for a stranger anywhere else."""
    row = _db.execute("SELECT lang FROM users WHERE user_id = ?", (user_id,)).fetchone()
    if row is None and chat_id:
        row = _db.execute("SELECT u.lang FROM groups g JOIN users u ON u.user_id = g.owner"
                          " WHERE g.chat_id = ?", (chat_id,)).fetchone()
    return row["lang"] if row else new


def set_lang(user_id: int, lang: str) -> bool:
    """The language a user is written to in from now on. True when it changed."""
    with _db:
        return _db.execute("UPDATE users SET lang = ? WHERE user_id = ? AND lang != ?",
                           (lang, user_id, lang)).rowcount > 0


def save_settings(user_id: int, settings: users.Settings, profile: int = 0) -> int:
    """A profile of the user's saved: `profile` by its id, or with 0 their
    first, made if they have none yet. Its id."""
    with _db:
        if not profile:
            row = _db.execute("SELECT id FROM profiles WHERE user_id = ? ORDER BY id LIMIT 1",
                              (user_id,)).fetchone()
            if row is None:
                return _db.execute(
                    "INSERT INTO profiles (user_id, settings, at) VALUES (?,?,?)",
                    (user_id, settings.to_json(), now())).lastrowid or 0
            profile = row[0]
        _db.execute("UPDATE profiles SET settings = ? WHERE id = ? AND user_id = ?",
                    (settings.to_json(), profile, user_id))
    return profile


def add_profile(user_id: int, settings: users.Settings, most: int) -> int | None:
    """A new profile, unless the user has `most` already: its id, or None."""
    with _db:
        have = _db.execute("SELECT COUNT(*) FROM profiles WHERE user_id = ?",
                           (user_id,)).fetchone()[0]
        if have >= most:
            return None
        return _db.execute("INSERT INTO profiles (user_id, settings, at) VALUES (?,?,?)",
                           (user_id, settings.to_json(), now())).lastrowid


def drop_profile(user_id: int, profile: int) -> bool:
    """A profile deleted, unless it is the user's last: True when it was."""
    with _db:
        cur = _db.execute(
            "DELETE FROM profiles WHERE id = ? AND user_id = ? AND"
            " (SELECT COUNT(*) FROM profiles WHERE user_id = ?) > 1",
            (profile, user_id, user_id))
    return cur.rowcount > 0


def finish_setup(user_id: int, trial: str, days: int) -> bool:
    """«Готово»: set up, and no longer stopped. The first time — set_up goes
    from 0 to 1 once — a user on the default plan gets `trial` for `days`
    (users.TRIAL_PLAN). True when the trial began."""
    at = now()
    with _db:
        first = _db.execute("UPDATE users SET set_up = 1 WHERE user_id = ? AND set_up = 0",
                            (user_id,)).rowcount > 0
        trial_began = first and _db.execute(
            "UPDATE users SET plan = ?, paid_until = ?, reminded = NULL WHERE user_id = ?"
            " AND plan = ? AND paid_until IS NULL",
            (trial, at + days * users.DAY, user_id, users.DEFAULT_PLAN)).rowcount > 0
    set_flag(user_id, "stopped", False)
    return trial_began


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


def set_plan(user_id: int, plan: str, until: int | None = None,
             notice: Callable[[users.User], dict] | None = None) -> bool:
    """/plan: the plan, ending at `until` or never. True when either changed.
    Which plans there are is users.plans()'s, and what one allows
    users.allows()'s; nothing here reads the name. The end it set is kept
    (`given`), so that /user can tell a plan given from one paid for since
    (plan_source). With `notice`, a plan given — not the default one, which
    ends it — queues notice(user) to whoever takes messages, in the same
    transaction."""
    with _db:
        cur = _db.execute(
            "UPDATE users SET plan = ?, paid_until = ?, reminded = NULL, given = ?"
            " WHERE user_id = ? AND (plan IS NOT ? OR paid_until IS NOT ?)",
            (plan, until, until if users.ends(plan) else None, user_id, plan, until))
        if cur.rowcount:
            _release(user_id, plan, now())
            found = user(user_id)
            if notice and found and users.ends(plan) and found.takes_messages:
                _owe(user_id, "plan", notice(found))
    return cur.rowcount > 0


# --- groups ------------------------------------------------------------------

def _group(row: sqlite3.Row, profiles: list[tuple[int, users.Settings]] | None = None
           ) -> users.User:
    """A group's feed, as the reader the matching and the screens take
    (users.User, `group` its id): set up once the bot is in the chat, and
    reachable while it is there and may write."""
    chat = row["chat_id"]
    if profiles is None:
        profiles = _profiles([chat]).get(chat, []) if chat is not None else []
    first, settings = profiles[0] if profiles else (0, users.Settings())
    return users.User(
        id=chat or 0, name=row["title"], joined=row["at"], active=row["bound"] or row["at"],
        settings=settings, profile=first, profiles=profiles, set_up=chat is not None,
        reachable=bool(row["present"] and row["can_post"]), plan=row["plan"],
        paid_until=row["paid_until"], group=row["id"], owner=row["owner"],
        present=bool(row["present"]), can_post=bool(row["can_post"]), lang=lang(row["owner"]),
        forum=bool(row["forum"]), thread=row["thread"] or 0, thread_name=row["thread_name"])


def _groups(rows: list[sqlite3.Row]) -> list[users.User]:
    """Groups of many rows, their profiles read at once."""
    found = _profiles([r["chat_id"] for r in rows if r["chat_id"] is not None])
    return [_group(r, found.get(r["chat_id"], [])) for r in rows]


def group(group_id: int) -> users.User | None:
    row = _db.execute("SELECT * FROM groups WHERE id = ?", (group_id,)).fetchone()
    return _group(row) if row else None


def group_at(chat_id: int) -> users.User | None:
    """The group whose feed goes to this chat, if any."""
    row = _db.execute("SELECT * FROM groups WHERE chat_id = ?", (chat_id,)).fetchone()
    return _group(row) if row else None


def groups_of(owner: int) -> list[users.User]:
    """The groups a user pays for, the first paid first."""
    return _groups(_db.execute("SELECT * FROM groups WHERE owner = ? ORDER BY id",
                               (owner,)).fetchall())


def group_token(group_id: int) -> str | None:
    """The token of the link that adds the bot to a group paid for and not
    added yet; None once it is, and while its plan is not a group's — Team
    ended before the bot was added: a renewal makes the link good again."""
    row = _db.execute("SELECT token, plan FROM groups WHERE id = ? AND chat_id IS NULL",
                      (group_id,)).fetchone()
    return row["token"] if row and users.allows(row["plan"]).group else None


def group_of_link(token: str) -> users.User | None:
    """The group a link's token adds the bot to, while the link is good —
    paid for, not added yet, on a group's plan, as group_token has it."""
    row = _db.execute("SELECT * FROM groups WHERE token = ? AND chat_id IS NULL",
                      (token,)).fetchone()
    return _group(row) if row and users.allows(row["plan"]).group else None


def group_paid(group_id: int) -> int | None:
    """The last invoice paid for a group: the number its owner names to
    support."""
    row = _db.execute("SELECT id FROM payments WHERE group_id = ? AND status = 'paid'"
                      " ORDER BY done DESC, id DESC LIMIT 1", (group_id,)).fetchone()
    return row[0] if row else None


def active_groups() -> list[users.User]:
    """Every group anything is sent to: the bot is in it and may write, and
    its plan is a group's (users.User.gets_cards) — before what each one
    wants is matched."""
    return [g for g in _groups(_db.execute(
        "SELECT * FROM groups WHERE chat_id IS NOT NULL AND present = 1 AND can_post = 1"
        " ORDER BY id").fetchall()) if g.gets_cards]


def reader(chat_id: int) -> users.User | None:
    """Whoever a chat is: the user whose DM it is, or the group whose chat it
    is — Telegram gives a person a positive id and a group a negative one."""
    return user(chat_id) if chat_id > 0 else group_at(chat_id)


def group_bind(token: str, chat_id: int, title: str | None,
               notice: Callable[[users.User], dict]) -> users.User | None:
    """The bot was added to a chat by a paid group's link: the group bound
    to it, in one transaction — the token used up, the owner's first profile
    copied as the group's, so the feed starts at once and the owner changes
    it from their settings, and `notice(group)` queued to the owner.

    A chat whose group's Team ended takes the new one in its place: the
    term just paid for moves onto the group the chat has — its profiles,
    cards and numbers with it — and the group the link made is gone, its
    payments the old one's. Whoever bought a second group for a chat that
    had one gets that one back, not money spent on a link that binds
    nothing. None when the token is no unused one's, its group's Team ended
    before it was used — a group bound then would be told cards come, and
    none would — or the chat's feed runs already."""
    at = now()
    with _db:
        row = _db.execute("SELECT * FROM groups WHERE token = ? AND chat_id IS NULL",
                          (token,)).fetchone()
        if row is None or not users.allows(row["plan"]).group:
            return None
        held = _db.execute("SELECT id, plan FROM groups WHERE chat_id = ?", (chat_id,)).fetchone()
        if held is not None:
            if users.allows(held["plan"]).group:
                return None
            _db.execute("UPDATE payments SET group_id = ? WHERE group_id = ?",
                        (held["id"], row["id"]))
            _db.execute("DELETE FROM groups WHERE id = ?", (row["id"],))
            _db.execute("UPDATE groups SET owner = ?, plan = ?, paid_until = ?, reminded = NULL,"
                        " title = COALESCE(?, title), bound = ?, present = 1, can_post = 1"
                        " WHERE id = ?", (row["owner"], row["plan"], row["paid_until"], title,
                                          at, held["id"]))
            row = dict(row, id=held["id"])
        else:
            _db.execute("UPDATE groups SET chat_id = ?, title = ?, token = NULL, bound = ?,"
                        " present = 1, can_post = 1 WHERE id = ?", (chat_id, title, at, row["id"]))
        if not _db.execute("SELECT 1 FROM profiles WHERE user_id = ?", (chat_id,)).fetchone():
            _db.execute("INSERT INTO profiles (user_id, settings, at) SELECT ?, settings, ?"
                        " FROM profiles WHERE user_id = ? ORDER BY id LIMIT 1",
                        (chat_id, at, row["owner"]))
        found = group(row["id"])
        _owe(row["owner"], "group", notice(found))
        _count(GLOBAL, "group:bound")
    return found


def group_forum(chat_id: int, forum: bool) -> None:
    """Whether a group's chat has topics, as Telegram last showed it: once it
    has none, the topic its feed went to is forgotten."""
    with _db:
        _db.execute("UPDATE groups SET forum = ? WHERE chat_id = ? AND forum != ?",
                    (int(forum), chat_id, int(forum)))
        if not forum:
            _db.execute("UPDATE groups SET thread = NULL, thread_name = NULL"
                        " WHERE chat_id = ? AND thread IS NOT NULL", (chat_id,))


def group_thread(chat_id: int, thread: int | None, name: str | None) -> None:
    """The topic a group's feed goes to (/here): None for General."""
    with _db:
        _db.execute("UPDATE groups SET thread = ?, thread_name = ? WHERE chat_id = ?",
                    (thread or None, name if thread else None, chat_id))


def group_title(chat_id: int, title: str | None) -> None:
    """The group's name as Telegram shows it now."""
    if title:
        with _db:
            _db.execute("UPDATE groups SET title = ? WHERE chat_id = ? AND title IS NOT ?",
                        (title, chat_id, title))


def group_flags(chat_id: int, present: bool, can_post: bool,
                notice: Callable[[users.User], dict] | None = None) -> users.User | None:
    """What Telegram says of the bot in a group: in it or not, allowed to
    write there or not. When that changed, in one transaction: counted —
    `group:removed`, `group:muted`, or `group:back` once it may write again
    — and `notice(group)` queued to the owner. The group as it is now; None
    when nothing changed, or no feed goes to the chat. What was queued for a
    group that cannot be written to is the caller's to drop (outbox_skip)."""
    with _db:
        row = _db.execute("SELECT id, present, can_post FROM groups WHERE chat_id = ?",
                          (chat_id,)).fetchone()
        if row is None or (bool(row["present"]), bool(row["can_post"])) == (present, can_post):
            return None
        _db.execute("UPDATE groups SET present = ?, can_post = ? WHERE id = ?",
                    (int(present), int(can_post), row["id"]))
        was = row["present"] and row["can_post"]
        if was and not present:
            _count(GLOBAL, "group:removed")
        elif was and not can_post:
            _count(GLOBAL, "group:muted")
        elif not was and present and can_post:
            _count(GLOBAL, "group:back")
        found = group(row["id"])
        if notice is not None and found is not None:
            _owe(found.owner, "group", notice(found))
    return found


# Where a group's chat id is kept, besides `groups`: what moves with it when
# Telegram makes the group a supergroup under a new id.
_CHAT_COLUMNS = (("profiles", "user_id"), ("outbox", "chat_id"), ("deliveries", "chat_id"),
                 ("takes", "chat_id"), ("user_days", "user_id"))


def group_migrate(old: int, new: int) -> bool:
    """A group Telegram moved to a new chat id (a supergroup made of it):
    the id changed everywhere it is kept — the group, its profiles, what is
    queued for it and what it was sent, the «Беру» on its cards and its
    numbers — in one transaction. True when there was a group to move; a
    second word of the same move finds none."""
    with _db:
        if _db.execute("UPDATE groups SET chat_id = ? WHERE chat_id = ?", (new, old)).rowcount == 0:
            return False
        for table, column in _CHAT_COLUMNS:
            _db.execute(f"UPDATE {table} SET {column} = ? WHERE {column} = ?", (new, old))
        _count(GLOBAL, "group:moved")
    return True


def give_group(owner: int, plan: str, until: int | None,
               notice: Callable[[users.User], dict]) -> users.User:
    """/plan with a group's plan for a person: a new group of theirs on it,
    made as a paid Team makes one — with the token of the link that adds the
    bot — and `notice(group)`, the message with that link, queued to them, in
    one transaction. The group as it is now."""
    with _db:
        group_id = _db.execute(
            "INSERT INTO groups (owner, token, plan, paid_until, at) VALUES (?,?,?,?,?)",
            (owner, secrets.token_urlsafe(16), plan, until, now())).lastrowid
        found = group(group_id)
        _owe(owner, "plan", notice(found))
    return found


def set_group_plan(group_id: int, plan: str, until: int | None = None) -> bool:
    """/plan for a group: as set_plan. True when either changed."""
    with _db:
        return _db.execute(
            "UPDATE groups SET plan = ?, paid_until = ?, reminded = NULL WHERE id = ?"
            " AND (plan IS NOT ? OR paid_until IS NOT ?)",
            (plan, until, group_id, plan, until)).rowcount > 0


def take(chat_id: int, order_id: int, user_id: int, name: str, on: bool
         ) -> tuple[bool, sqlite3.Row | None]:
    """«Беру» on a group's card: `user_id` takes the order — or, with `on`
    False, lets it go — in one transaction. The first to take it holds it:
    a second take finds it held and changes nothing, and only who holds it
    can let it go. Counted `took` in the group's own numbers, on the day it
    was taken, and taken off that day again when it is let go. (Whether it
    changed, who holds it now.)"""
    with _db:
        if on:
            changed = _db.execute(
                "INSERT OR IGNORE INTO takes (chat_id, order_id, user_id, name, at)"
                " VALUES (?,?,?,?,?)", (chat_id, order_id, user_id, name[:64], now())
            ).rowcount > 0
            if changed:
                _bump_user(chat_id, ["took"])
        else:
            held = _db.execute("SELECT at FROM takes WHERE chat_id = ? AND order_id = ?"
                               " AND user_id = ?", (chat_id, order_id, user_id)).fetchone()
            changed = held is not None
            if changed:
                _db.execute("DELETE FROM takes WHERE chat_id = ? AND order_id = ?",
                            (chat_id, order_id))
                _bump_user(chat_id, ["took"], -1, day_at(held["at"]))
        holder = taken(chat_id, order_id)
    return changed, holder


def taken(chat_id: int, order_id: int) -> sqlite3.Row | None:
    """Who took this order in this group, and when; None while it is free."""
    return _db.execute("SELECT * FROM takes WHERE chat_id = ? AND order_id = ?",
                       (chat_id, order_id)).fetchone()


def group_counts(first_day: str, last_day: str) -> dict[str, int]:
    """The owner's numbers about the groups. As they are now: `total`, the
    groups the bot was added to; `active`, the ones whose feed goes there
    (active_groups); `gone`, added and since removed or not allowed to
    write; `waiting`, paid for, running and not added yet. Over an inclusive
    range of days, from the groups' own numbers: `cards` sent to them and
    `took`, «Беру» pressed on them and not let go; and from the counters,
    how many times a group was `bound`, the bot `removed` from one or `muted`
    in one, `back`, and a group `moved` to a supergroup's id."""
    row = _db.execute(
        "SELECT COUNT(chat_id) total,"
        " TOTAL(chat_id IS NOT NULL AND (present = 0 OR can_post = 0)) gone,"
        " TOTAL(chat_id IS NULL AND paid_until > ?) waiting FROM groups", (now(),)).fetchone()
    cards, took = _db.execute(
        "SELECT TOTAL(CASE WHEN kind = 'cards' THEN n END), TOTAL(CASE WHEN kind = 'took' THEN n END)"
        " FROM user_days WHERE day BETWEEN ? AND ? AND kind IN ('cards', 'took')"
        " AND user_id IN (SELECT chat_id FROM groups WHERE chat_id IS NOT NULL)",
        (first_day, last_day)).fetchone()
    moves = _family("group:", first_day, last_day)
    return {"total": row["total"], "active": len(active_groups()), "gone": int(row["gone"]),
            "waiting": int(row["waiting"]), "cards": int(cards), "took": int(took),
            **{key: moves.get(key, 0) for key in ("bound", "removed", "muted", "back", "moved")}}


# --- payments ----------------------------------------------------------------

def payment_open(user_id: int, plan: str, months: int, usd: int,
                 group_id: int | None = None, stars: int | None = None,
                 promo: str | None = None) -> int:
    """An invoice about to be asked of the provider: its id, which is the
    provider's order id too, so a retry never makes a second one. A group's
    plan is for the group `group_id`, or with None for a new one. With
    `stars`, it is paid in Telegram Stars, that many. `promo` is the promo
    code the sum is with."""
    with _db:
        return _db.execute(
            "INSERT INTO payments (user_id, group_id, plan, months, usd, stars, promo, at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (user_id, group_id, plan, months, usd, stars, promo, now())).lastrowid or 0


def payment_waiting(user_id: int, plan: str, months: int, since: int,
                    group_id: int | None = None, stars: bool = False,
                    promo: str | None = None) -> sqlite3.Row | None:
    """The user's open invoice for the same plan, term, group and promo code
    made since `since`, in Stars or not as `stars` says, if any: a second tap shows it
    again rather than asking the provider for another. One in Stars that
    Telegram was told yes to is not shown again: it is never told yes twice
    (payment_checkout)."""
    return _db.execute(
        "SELECT * FROM payments WHERE user_id = ? AND plan = ? AND months = ? AND status = 'open'"
        " AND group_id IS ? AND invoice IS NOT NULL AND at >= ? AND (stars IS NOT NULL) = ?"
        " AND promo IS ? AND COALESCE(detail, '') != 'checkout' ORDER BY id DESC LIMIT 1",
        (user_id, plan, months, group_id, since, stars, promo)).fetchone()


def payments_open(user_id: int, since: int) -> int:
    """How many of the user's invoices in crypto made after `since` are
    still open: those they could still pay, for billing.OPEN_MOST. One in
    Stars is never asked of a provider, and is not counted."""
    return _db.execute(
        "SELECT COUNT(*) FROM payments WHERE status = 'open' AND user_id = ? AND at > ?"
        " AND stars IS NULL", (user_id, since)).fetchone()[0]


def promo_codes(but: int = 0, code: str | None = None) -> list[users.PromoCode]:
    """Every promo code, or the one `code`, the newest first, each with how
    many people have spent it. An open invoice holds its payer's place, so a
    code never sells to more than it was made for; a refund does not give the
    place back. `but`: the user whose own place is not counted."""
    return [users.PromoCode(*row) for row in _db.execute(
        "SELECT code, percent, uses, until, (SELECT COUNT(DISTINCT user_id) FROM payments"
        " WHERE promo = code AND status IN ('open', 'paid', 'refunded') AND user_id != ?)"
        " FROM promo_codes WHERE ? IS NULL OR code = ? ORDER BY at DESC, code", (but, code, code))]


def promo_code(code: str, but: int = 0) -> users.PromoCode | None:
    return next(iter(promo_codes(but, code)), None)


def promo_set(code: str, percent: int, uses: int, until: int) -> None:
    """/promo: a code made, or one there is given other terms - who has spent
    it stays counted. Stopped, it is one whose end is now."""
    with _db:
        _db.execute("INSERT INTO promo_codes (code, percent, uses, until, at) VALUES (?,?,?,?,?)"
                    " ON CONFLICT (code) DO UPDATE SET percent = excluded.percent,"
                    " uses = excluded.uses, until = excluded.until",
                    (code, percent, uses, until, now()))


def promo_spent(user_id: int, code: str) -> bool:
    """Whether the user has bought with this code already."""
    return _db.execute("SELECT 1 FROM payments WHERE user_id = ? AND promo = ?"
                       " AND status IN ('paid', 'refunded') LIMIT 1",
                       (user_id, code)).fetchone() is not None


def promo_apply(user_id: int, code: str | None) -> None:
    """The code the user's next purchase is with, in place of any before it."""
    with _db:
        _db.execute("UPDATE users SET promo = ? WHERE user_id = ?", (code, user_id))


def promo_of(user_id: int) -> users.PromoCode | None:
    """The code the user applied, while it still sells to them."""
    row = _db.execute("SELECT promo FROM users WHERE user_id = ?", (user_id,)).fetchone()
    code = promo_code(row["promo"], but=user_id) if row and row["promo"] else None
    return code if code and code.live else None


def promo_lapsed(user_id: int) -> str | None:
    """The code the user applied, if it has ended or run out since: taken
    off them, and named, once, so they can be told."""
    row = _db.execute("SELECT promo FROM users WHERE user_id = ?", (user_id,)).fetchone()
    if not row or not row["promo"] or promo_of(user_id):
        return None
    promo_apply(user_id, None)
    return row["promo"]


def payment_invoice(payment_id: int, invoice: str, url: str | None) -> None:
    with _db:
        _db.execute("UPDATE payments SET invoice = ?, url = ? WHERE id = ?",
                    (invoice, url, payment_id))


def payment(payment_id: int) -> sqlite3.Row | None:
    return _db.execute("SELECT * FROM payments WHERE id = ?", (payment_id,)).fetchone()


def invoices(user_id: int, limit: int) -> tuple[list[sqlite3.Row], int]:
    """A person's last `limit` invoices, the newest first, and how many they
    opened in all: what /user lists for the admins, by the number every
    notice about money tells the payer to name."""
    rows = _db.execute("SELECT * FROM payments WHERE user_id = ? ORDER BY id DESC LIMIT ?",
                       (user_id, limit)).fetchall()
    (count,) = _db.execute("SELECT COUNT(*) FROM payments WHERE user_id = ?",
                           (user_id,)).fetchone()
    return rows, count


def plan_source(user_id: int) -> tuple[str, int | None]:
    """Where a person's plan came from, for /user: `given` by /plan — one
    with no end, or ending when /plan said it would (`given`) — `paid`, with
    the last invoice for their own plan paid since they came, or the
    `trial`; "" for the default plan, which comes from nowhere. A payment
    after /plan moves the end, and a /plan after a payment sets its own."""
    row = _db.execute("SELECT plan, paid_until, given, joined FROM users WHERE user_id = ?",
                      (user_id,)).fetchone()
    if row is None or not users.ends(row["plan"]):
        return "", None
    if row["paid_until"] is None or row["paid_until"] == row["given"]:
        return "given", None
    # Since they came: a person erased and back is a new user, whose old
    # payments are kept for the accounts and bought them nothing.
    for paid in _db.execute(
            "SELECT id, plan FROM payments WHERE user_id = ? AND status = 'paid' AND done >= ?"
            " ORDER BY done DESC, id DESC", (user_id, row["joined"])):
        if not users.allows(paid["plan"]).group:
            return "paid", paid["id"]
    # Nothing else gives a plan with an end: the trial gives TRIAL_PLAN, and
    # any other came from a /plan of before `given` was kept.
    return ("trial", None) if row["plan"] == users.TRIAL_PLAN else ("given", None)


def open_payments() -> list[sqlite3.Row]:
    """Every invoice the provider has not settled yet, the oldest first."""
    return _db.execute("SELECT * FROM payments WHERE status = 'open' ORDER BY id").fetchall()


def late_payments(since: int) -> list[sqlite3.Row]:
    """Invoices in crypto made since `since` and closed unpaid when they ran
    out: the provider may say yet that they were paid (billing.check reads
    them again), the oldest first. One in Stars that ran out was never paid:
    Telegram asks the bot before it takes the Stars, and the bot says no to
    a closed one."""
    return _db.execute(
        "SELECT * FROM payments WHERE status = 'expired' AND invoice IS NOT NULL AND at >= ?"
        " AND stars IS NULL ORDER BY id", (since,)).fetchall()


def payment_moved_on(payment_id: int) -> bool:
    """Whether the payer of this invoice opened another after it, or paid
    one since it was made: that it ran out unpaid is no news to them."""
    return _db.execute(
        "SELECT 1 FROM payments p JOIN payments q ON q.user_id = p.user_id AND q.id != p.id"
        " WHERE p.id = ? AND (q.id > p.id OR (q.status = 'paid' AND q.done >= p.at)) LIMIT 1",
        (payment_id,)).fetchone() is not None


def payment_close(payment_id: int, status: str, detail: str = "", late: bool = False,
                  notice: dict | None = None) -> bool:
    """An open invoice that will never be paid — `failed` or `expired` —
    with the provider's word on why; with `late`, one closed `expired` that
    the provider has a new word on. `notice`, the message that tells whoever
    paid, is queued in the same transaction, so it is said once. True when
    it was so."""
    with _db:
        closed = _db.execute(
            "UPDATE payments SET status = ?, detail = ?, done = ?"
            " WHERE id = ? AND status IN ('open', ?)",
            (status, detail[:300], now(), payment_id, "expired" if late else "open")
        ).rowcount > 0
        if closed and notice is not None:
            (payer,) = _db.execute("SELECT user_id FROM payments WHERE id = ?",
                                   (payment_id,)).fetchone()
            _hears(payer, own_feed=False)
            _owe(payer, "plan", notice)
        return closed


def payment_checkout(payment_id: int) -> bool:
    """An open invoice in Stars that Telegram is about to take the Stars for,
    the bot having said yes: marked so (its `detail`), and never closed
    unpaid since, until the payment is found or GIVE_UP has gone by
    (billing). True when it was open and not told yes before: a second yes
    could let a second payment through whose message, if lost, nothing
    would look for."""
    with _db:
        return _db.execute(
            "UPDATE payments SET detail = 'checkout' WHERE id = ? AND status = 'open'"
            " AND stars IS NOT NULL AND COALESCE(detail, '') != 'checkout'",
            (payment_id,)).rowcount > 0


def payment_charge(payment_id: int, charge: str) -> bool:
    """Telegram's id of the Stars paid on an invoice, written down before
    anything else is done with them, so a refund can always name them. False
    when the invoice was paid with other Stars already: a second payment."""
    with _db:
        _db.execute("UPDATE payments SET charge = ? WHERE id = ? AND charge IS NULL",
                    (charge, payment_id))
        row = _db.execute("SELECT charge FROM payments WHERE id = ?", (payment_id,)).fetchone()
        return row is not None and row["charge"] == charge


def payment_refunded(payment_id: int, detail: str, notice: dict | None = None) -> bool:
    """An invoice whose Stars went back to its payer: `refunded`, with why;
    `notice`, the message that tells them, queued in the same transaction.
    The plan it bought, if any, is left as it is: what it was before cannot
    be told from what it is now. True when it was not refunded already."""
    with _db:
        done = _db.execute(
            "UPDATE payments SET status = 'refunded', detail = ?, done = ?"
            " WHERE id = ? AND status != 'refunded'",
            (detail[:300], now(), payment_id)).rowcount > 0
        if done and notice is not None:
            (payer,) = _db.execute("SELECT user_id FROM payments WHERE id = ?",
                                   (payment_id,)).fetchone()
            _hears(payer, own_feed=False)
            _owe(payer, "plan", notice)
        return done


# An invoice in Stars Telegram was told yes to, whose payment may be on its
# way: whatever else closes a user's invoices leaves it open, so that billing
# finds its payment and gives it back, or closes it once it never came.
_NOT_TOLD_YES = "NOT (stars IS NOT NULL AND COALESCE(detail, '') = 'checkout')"


def payments_expire(user_id: int, detail: str) -> int:
    """The user's open invoices closed `expired` with `detail` (/ban): how
    many. The provider's page of one still takes money for the rest of its
    hour, so it is read again for two days like any expired one (billing's
    late reads), and one paid after all reaches the admins. One in Stars
    Telegram was told yes to is left to billing (_NOT_TOLD_YES)."""
    with _db:
        return _db.execute(
            "UPDATE payments SET status = 'expired', detail = ?, done = ?"
            f" WHERE user_id = ? AND status = 'open' AND {_NOT_TOLD_YES}",
            (detail[:300], now(), user_id)).rowcount


def pay(payment_id: int, notice: Callable[[users.User], dict], detail: str = "",
        late: bool = False) -> users.User | None:
    """An invoice paid, in one transaction: marked so, the plan extended by
    it (users.extend) — the user's own, or for a group's plan
    (users.Allows.group) the group's the payment names, or a new group's,
    made here with the token of the link that adds the bot to it — the cards
    a plan made wait sent at once, and `notice(reader)`, the message that
    says so, queued to the user who paid. A person's plan and a group's are
    apart: neither is carried into the other. Only an open invoice is paid —
    or with `late`, one closed `expired` that the provider says was paid
    after all — so a status read twice extends nothing twice. The user or
    the group as they are now; None when it was not open, or was refused
    (below), and then left as it was for the caller to close."""
    at = now()
    with _db:
        row = _db.execute("SELECT * FROM payments WHERE id = ?", (payment_id,)).fetchone()
        payer = row and _db.execute(
            "SELECT plan, paid_until, banned, next_plan FROM users WHERE user_id = ?",
            (row["user_id"],)).fetchone()
        for_group = bool(row) and users.allows(row["plan"]).group
        # Read before this payment is marked paid, which would make the trial
        # a plan paid for.
        waits = bool(payer) and not for_group and users.waits(
            payer["plan"], payer["paid_until"], payer["next_plan"], row["plan"], at,
            plan_source(row["user_id"])[0] == "trial")
        before = payer
        if for_group:
            # A group's term is its owner's to buy: a payment naming someone
            # else's group is refused, and billing._trouble closes it
            # `failed` and tells the admins and the payer.
            before = (users.DEFAULT_PLAN, None) if row["group_id"] is None else _db.execute(
                "SELECT plan, paid_until FROM groups WHERE id = ? AND owner = ?",
                (row["group_id"], row["user_id"])).fetchone()
        # A payment of a user — or a group — who is gone is refused rather
        # than paid for nothing: billing._trouble closes it `failed` and
        # tells the admins, who sort it out with /plan or a refund. So is a
        # banned payer's (their bare row after /forget too): the plan would
        # be on an account that cannot use the bot, and nothing said to them
        # reaches them; the admins return it or lift the ban.
        if not payer or payer["banned"] or not before or _db.execute(
                "UPDATE payments SET status = 'paid', detail = ?, done = ?"
                " WHERE id = ? AND status IN ('open', ?)",
                (detail[:300], at, payment_id, "expired" if late else "open")).rowcount == 0:
            return None
        _hears(row["user_id"], own_feed=not for_group)
        # The code is spent: one purchase each.
        _db.execute("UPDATE users SET promo = NULL WHERE user_id = ? AND promo = ?",
                    (row["user_id"], row["promo"]))
        term = users.TERMS[row["months"]] * users.DAY
        plan, until = users.extend(before[0], before[1], row["plan"], term, at)
        if waits:
            _db.execute("UPDATE users SET next_plan = ?, next_term = next_term + ?"
                        " WHERE user_id = ?", (row["plan"], term, row["user_id"]))
            found = user(row["user_id"])
        elif for_group:
            group_id = row["group_id"]
            if group_id is None:
                group_id = _db.execute(
                    "INSERT INTO groups (owner, token, at) VALUES (?,?,?)",
                    (row["user_id"], secrets.token_urlsafe(16), at)).lastrowid
                _db.execute("UPDATE payments SET group_id = ? WHERE id = ?", (group_id, payment_id))
            _db.execute("UPDATE groups SET plan = ?, paid_until = ?, reminded = NULL WHERE id = ?",
                        (plan, until, group_id))
            found = group(group_id)
        else:
            _db.execute("UPDATE users SET plan = ?, paid_until = ?, reminded = NULL"
                        " WHERE user_id = ?", (plan, until, row["user_id"]))
            _release(row["user_id"], plan, at)
            found = user(row["user_id"])
        if found is not None:
            _owe(row["user_id"], "plan", notice(found))
    return found


def _hears(user_id: int, own_feed: bool) -> None:
    """In the caller's transaction: a payer who had stopped the bot hears of
    their payment, which a stop would hold back with every other message.
    Paid for their own plan, the stop is lifted, as «Готово» and /start
    lift it (decisions.md): paying asks for the feed, and a pause from
    before the stop stays theirs to lift. Paid for a group's feed, or money
    that bought nothing, the stop becomes a pause: the bot's word on it
    reaches them, and their own cards stay off as they asked."""
    if own_feed:
        if _db.execute("UPDATE users SET stopped = 0 WHERE user_id = ? AND stopped = 1",
                       (user_id,)).rowcount:
            _count(GLOBAL, "user:resumed")
    else:
        _db.execute("UPDATE users SET stopped = 0, paused = 1 WHERE user_id = ? AND stopped = 1",
                    (user_id,))


def _release(user_id: int, plan: str, at: float) -> None:
    """In the caller's transaction: when `plan` holds no card back, the
    cards the plan before it held are sent now, and the line that its cards
    ran out today — no longer true — goes if it is still to be sent."""
    if users.allows(plan).delay:
        return
    _db.execute("UPDATE outbox SET not_before = ? WHERE chat_id = ? AND order_id IS NOT NULL"
                " AND lost = 0 AND tries = 0 AND not_before > ?", (at, user_id, at))
    _db.execute("DELETE FROM outbox WHERE chat_id = ? AND batch = ? AND tries = 0",
                (user_id, f"capped:{user_id}"))


def _owe(user_id: int, batch: str, body: dict, not_before: float = 0) -> None:
    """One message to one user queued, in the caller's transaction."""
    _db.execute("INSERT INTO outbox (chat_id, priority, batch, body, at, not_before)"
                " VALUES (?,?,?,?,?,?)",
                (user_id, OUTBOX_CARD, f"{batch}:{user_id}", json.dumps(body, ensure_ascii=False),
                 time.time(), not_before))


# Where a plan is kept: a person's in `users`, a group's in `groups` — the
# table and its key, by `group`.
_PLAN_ROWS = {False: ("users", "user_id"), True: ("groups", "id")}


def _payer(key: int, group: bool) -> int:
    """Whom a plan's messages go to: the user, or the group's owner."""
    if not group:
        return key
    row = _db.execute("SELECT owner FROM groups WHERE id = ?", (key,)).fetchone()
    return row[0] if row else 0


def plans_ending(before: int, group: bool = False) -> list[users.User]:
    """Users — or with `group`, groups — whose plan ends before `before` and
    who were not reminded of this end yet."""
    table, key = _PLAN_ROWS[group]
    rows = _db.execute(
        f"SELECT * FROM {table} WHERE paid_until IS NOT NULL AND paid_until < ?"
        f" AND reminded IS NOT paid_until ORDER BY {key}", (before,)).fetchall()
    return _groups(rows) if group else _users(rows)


def plans_ended(at: int, group: bool = False) -> list[users.User]:
    """Users — or groups — whose plan has an end, and it has come by `at`."""
    table, key = _PLAN_ROWS[group]
    rows = _db.execute(f"SELECT * FROM {table} WHERE paid_until IS NOT NULL AND paid_until <= ?"
                       f" ORDER BY {key}", (at,)).fetchall()
    return _groups(rows) if group else _users(rows)


def remind(key: int, until: int, body: dict, group: bool = False) -> bool:
    """The reminder that a plan ends at `until` queued, once per end: a
    renewal moves the end, and the next one is reminded of again. `key` is
    a user's id, or with `group` a group's (its owner is reminded)."""
    table, column = _PLAN_ROWS[group]
    with _db:
        if _db.execute(f"UPDATE {table} SET reminded = paid_until WHERE {column} = ?"
                       " AND paid_until = ? AND reminded IS NOT paid_until",
                       (key, until)).rowcount == 0:
            return False
        _owe(_payer(key, group), "plan", body)
    return True


def end_plan(key: int, until: int, body: dict, at: int | None = None, group: bool = False,
             group_body: dict | None = None) -> bool:
    """A plan whose end `until` has come by `at` (now): the default plan
    again, and `body` queued to say so to the user — or the group's owner,
    and `group_body` to the group itself — in one transaction, unless it was
    renewed meanwhile. A group on the default plan gets no more cards."""
    table, column = _PLAN_ROWS[group]
    with _db:
        if _db.execute(f"UPDATE {table} SET plan = ?, paid_until = NULL, reminded = NULL"
                       f" WHERE {column} = ? AND paid_until = ? AND paid_until <= ?",
                       (users.DEFAULT_PLAN, key, until, now() if at is None else at)
                       ).rowcount == 0:
            return False
        _owe(_payer(key, group), "plan", body)
        chat = group and _db.execute("SELECT chat_id FROM groups WHERE id = ?", (key,)).fetchone()
        if chat and chat[0] is not None and group_body is not None:
            _owe(chat[0], "plan", group_body)
    return True


def start_next(user_id: int, until: int, body: dict, at: int | None = None) -> bool:
    """The trial whose end `until` has come by `at` (now), and a plan that
    waited for it (users.waits): that plan now, for its whole term from
    that end, and `body` queued to say so — in one transaction, unless it
    was renewed meanwhile. end_plan's twin for a person with a plan
    waiting."""
    with _db:
        if _db.execute("UPDATE users SET plan = next_plan, paid_until = paid_until + next_term,"
                       " reminded = NULL, next_plan = NULL, next_term = 0"
                       " WHERE user_id = ? AND paid_until = ? AND paid_until <= ?"
                       " AND next_plan IS NOT NULL",
                       (user_id, until, now() if at is None else at)).rowcount == 0:
            return False
        _owe(user_id, "plan", body)
    return True


def start_now(user_id: int, plan: str, at: int | None = None) -> users.User | None:
    """«⚡ сейчас»: the plan waiting (users.waits), `plan` by name, from
    now instead of after the trial — what is left of the trial carried into
    it at the ratio of the prices, as an upgrade's is (users.extend). The
    user as they are now; None when nothing by that name waits."""
    at = now() if at is None else at
    with _db:
        row = _db.execute("SELECT plan, paid_until, next_plan, next_term FROM users"
                          " WHERE user_id = ?", (user_id,)).fetchone()
        if row is None or row["next_plan"] != plan:
            return None
        new, until = users.extend(row["plan"], row["paid_until"], plan, row["next_term"], at)
        _db.execute("UPDATE users SET plan = ?, paid_until = ?, reminded = NULL,"
                    " next_plan = NULL, next_term = 0 WHERE user_id = ?", (new, until, user_id))
        _release(user_id, new, at)
    return user(user_id)


def cards_on(chat_id: int, at: float) -> int:
    """Cards a user was sent on the day `at` falls on, or is owed to be sent
    that day: what a plan's daily limit is held against. By the day a card
    goes out rather than the day it was queued, so a card held past midnight
    counts once, against the day it arrives."""
    key = day_at(at)
    start, end = day_span(key, key)
    sent = _db.execute("SELECT n FROM user_days WHERE user_id = ? AND day = ? AND kind = 'cards'",
                       (chat_id, key)).fetchone()
    owed = _db.execute(
        "SELECT COUNT(*) FROM outbox WHERE chat_id = ? AND order_id IS NOT NULL AND lost = 0"
        " AND MAX(at, not_before) >= ? AND MAX(at, not_before) < ?",
        (chat_id, start, end)).fetchone()[0]
    return (sent[0] if sent else 0) + owed


def capped(chat_id: int, body: dict, not_before: float) -> bool:
    """A card kept from a user by their plan's daily limit, counted
    `capped` in their numbers on the day it would have arrived,
    `not_before`; the first of that day queues `body`, which says so, then.
    True when it was the first."""
    on = day_at(not_before)
    with _db:
        _bump_user(chat_id, ["capped"], on=on)
        first = _db.execute("SELECT n FROM user_days WHERE user_id = ? AND day = ?"
                            " AND kind = 'capped'", (chat_id, on)).fetchone()[0] == 1
        if first:
            _owe(chat_id, "capped", body, not_before)
    return first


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


# --- a person erased on request ----------------------------------------------

# What forget() changes, of what footprint() counts: anything else it counts
# is kept. With none of these left, there is nothing to erase.
ERASED = ("user", "profiles", "days", "marks", "deliveries", "outbox", "takes", "groups",
          "legacy", "open", "links")
# A banned person's row once forget() has been through it: the id and the
# ban, and nothing that says who they are or what they wanted.
_BARE = "name IS NULL AND username IS NULL AND settings IN ('', '{}') AND active = joined"


def _runs(group: sqlite3.Row) -> bool:
    """A group whose feed goes to a chat: other people read it."""
    return group["chat_id"] is not None and users.allows(group["plan"]).group


def running_groups(user_id: int) -> list[users.User]:
    """The Team groups a person pays for whose feed goes to a chat: forget()
    leaves them, and their owner, as they are until the plan is ended."""
    return [g for g in groups_of(user_id) if g.id and g.allows.group]


def footprint(user_id: int) -> dict[str, int]:
    """What the store keeps under one person's Telegram id, by what forget()
    does with it. Erased: `user`, their row of `users` with anything of them
    in it (1 or 0; a `banned` one's row stays, bare); `profiles`; `days`, the
    rows of their own numbers; `marks`, their «Отписал»; `deliveries`, the
    cards written down as theirs; `outbox`, what is owed to them or was given
    up on; `takes`, their «Беру» in groups; `groups`, the Team groups they
    own that no longer run or were never added; `legacy`, their row of the
    old feed's `subscribers`. Kept: `payments`, of which `paid` were paid,
    `open` are closed and `links` lose the link to the provider's page."""
    def count(sql: str) -> int:
        return _db.execute(sql, (user_id,)).fetchone()[0]

    row = _db.execute(f"SELECT banned, {_BARE} bare FROM users WHERE user_id = ?",
                      (user_id,)).fetchone()
    owned = _db.execute("SELECT chat_id, plan FROM groups WHERE owner = ?", (user_id,)).fetchall()
    return {
        "user": int(row is not None and not (row["banned"] and row["bare"])),
        "banned": int(bool(row and row["banned"])),
        "profiles": count("SELECT COUNT(*) FROM profiles WHERE user_id = ?"),
        "days": count("SELECT COUNT(*) FROM user_days WHERE user_id = ?"),
        "marks": count("SELECT COUNT(*) FROM marks WHERE user_id = ?"),
        "deliveries": count("SELECT COUNT(*) FROM deliveries WHERE chat_id = ?"),
        "outbox": count("SELECT COUNT(*) FROM outbox WHERE chat_id = ?"),
        "takes": count("SELECT COUNT(*) FROM takes WHERE user_id = ?"),
        "groups": sum(not _runs(g) for g in owned),
        "legacy": count("SELECT COUNT(*) FROM subscribers WHERE user_id = ?")
        if "subscribers" in _tables() else 0,
        "payments": count("SELECT COUNT(*) FROM payments WHERE user_id = ?"),
        "paid": count("SELECT COUNT(*) FROM payments WHERE user_id = ? AND status = 'paid'"),
        "open": count("SELECT COUNT(*) FROM payments WHERE user_id = ? AND status = 'open'"),
        "links": count("SELECT COUNT(*) FROM payments WHERE user_id = ? AND url IS NOT NULL"),
    }


def forget(user_id: int) -> dict[str, int] | None:
    """/forget: one person's data erased on their request, in one
    transaction — what footprint() counted, which it returns, as it was just
    before. Everything that is theirs alone goes: their row of `users`, their
    profiles and own numbers, their «Отписал», the cards written down as
    theirs and whatever was owed to them (counted skipped, as a ban counts
    it), their row of the old feed's `subscribers` — which every start reads
    into `users` again — and the Team groups they own that no longer run, with
    everything kept under the group's chat. Their «Беру» in someone else's
    group is let go, as they would let it go. Nothing of anyone else's
    changes: the orders, the claims, the other readers' cards and marks, and
    the counters of /stats, which hold no name.

    Kept: their payments, for the accounts, keyed by the id alone — an open
    invoice closed `expired`, so that one paid after all still reaches the
    admins (billing reads an expired one again for two days, and finds no
    payer to extend) — or, in Stars and told yes, left open for billing to
    find its payment and give it back — and the link to the provider's
    page, which can show the payer's wallet, gone. A banned person keeps a
    bare row with the id and the ban: with none, their next /start would
    make a new user, with a new trial.

    None, with nothing changed, while they own a group whose feed goes to a
    chat (running_groups): others read it, and its plan is to be ended first."""
    with _db:
        owned = _db.execute("SELECT id, chat_id, plan FROM groups WHERE owner = ?",
                            (user_id,)).fetchall()
        if any(_runs(g) for g in owned):
            return None
        found = footprint(user_id)
        for group in owned:
            if group["chat_id"] is not None:
                _erase_chat(group["chat_id"])
        _db.execute("DELETE FROM groups WHERE owner = ?", (user_id,))
        for held in _db.execute("SELECT chat_id, at FROM takes WHERE user_id = ?",
                                (user_id,)).fetchall():
            _bump_user(held["chat_id"], ["took"], -1, day_at(held["at"]))
        _db.execute("DELETE FROM takes WHERE user_id = ?", (user_id,))
        _db.execute("DELETE FROM marks WHERE user_id = ?", (user_id,))
        _erase_chat(user_id)
        _db.execute("UPDATE payments SET status = 'expired', detail = 'forgotten', done = ?"
                    f" WHERE user_id = ? AND status = 'open' AND {_NOT_TOLD_YES}",
                    (now(), user_id))
        _db.execute("UPDATE payments SET url = NULL WHERE user_id = ?", (user_id,))
        if found["legacy"]:
            _db.execute("DELETE FROM subscribers WHERE user_id = ?", (user_id,))
        if found["banned"]:
            _db.execute("UPDATE users SET name = NULL, username = NULL, promo = NULL, settings = '{}',"
                        " active = joined WHERE user_id = ?", (user_id,))
        else:
            _db.execute("DELETE FROM users WHERE user_id = ?", (user_id,))
    return found


def _erase_chat(chat_id: int) -> None:
    """In the caller's transaction: everything kept under one chat's id — a
    person's DM or a group's — gone (_CHAT_COLUMNS). What was still to be
    sent there is counted `delivery:skipped`, and a broadcast's row as one
    of its skipped, so the broadcast is reported once the rest has gone."""
    batches = [r[0] for r in _db.execute(
        "SELECT batch FROM outbox WHERE chat_id = ? AND lost = 0", (chat_id,))]
    if batches:
        _count(GLOBAL, "delivery:skipped", len(batches))
        _tally(batches, "skipped")
    for table, column in _CHAT_COLUMNS:
        _db.execute(f"DELETE FROM {table} WHERE {column} = ?", (chat_id,))


def audience() -> list[int]:
    """Whom a broadcast goes to: every user who has not stopped the bot, been
    banned or blocked it (users.User.takes_messages) — paused and not yet set
    up included."""
    return [r[0] for r in _db.execute(
        "SELECT user_id FROM users WHERE reachable = 1 AND stopped = 0 AND banned = 0"
        " ORDER BY user_id")]


def active_users() -> list[users.User]:
    """Everyone anything is sent to: set up, and not paused, stopped, banned
    or unreachable — before what each one wants is matched. Their settings
    are shared from one call to the next (_parsed): read them, never change
    them in place."""
    return _users(_db.execute(
        "SELECT * FROM users WHERE set_up = 1 AND reachable = 1 AND paused = 0"
        " AND stopped = 0 AND banned = 0 ORDER BY user_id").fetchall(), reuse=True)


def count_users() -> int:
    return _db.execute("SELECT COUNT(*) FROM users").fetchone()[0]


def latest_users(limit: int) -> list[users.User]:
    """The users who pressed /start last, newest first."""
    return _users(_db.execute(
        "SELECT * FROM users ORDER BY joined DESC, user_id DESC LIMIT ?", (limit,)).fetchall())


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


# The rows of `user_days` that are a person's: a group's are under its chat
# id, which Telegram makes negative, and counted apart (group_counts) — one
# group's two hundred cards a day are no person flooded, and nobody in a
# group presses «Отписал».
_PEOPLE = "user_id > 0"


def card_spread(first_day: str, last_day: str) -> list[int]:
    """How many cards each user who got any was sent over an inclusive range
    of days, the fewest first: how evenly the feed is shared out."""
    return [int(r[0]) for r in _db.execute(
        "SELECT SUM(n) total FROM user_days WHERE day BETWEEN ? AND ? AND kind = 'cards'"
        f" AND {_PEOPLE} GROUP BY user_id HAVING total > 0 ORDER BY total", (first_day, last_day))]


def flooded(first_day: str, last_day: str, per_day: int) -> int:
    """How many users were sent `per_day` cards or more on one day of an
    inclusive range."""
    return _db.execute(
        "SELECT COUNT(DISTINCT user_id) FROM user_days WHERE day BETWEEN ? AND ?"
        f" AND kind = 'cards' AND n >= ? AND {_PEOPLE}", (first_day, last_day, per_day)
    ).fetchone()[0]


def quiet_users(first_day: str, last_day: str) -> list[users.User]:
    """The users who get cards now, were there before `first_day` began and
    were sent none over the inclusive range: a feed that is on and silent —
    most often settings too narrow for what is posted. The flags are read as
    they are now: a pause taken off yesterday is not remembered, and reads
    the same. The longest here first."""
    start, _ = day_span(first_day, last_day)
    return _users(_db.execute(
        "SELECT * FROM users WHERE set_up = 1 AND reachable = 1 AND paused = 0"
        " AND stopped = 0 AND banned = 0 AND joined < ? AND user_id NOT IN"
        " (SELECT user_id FROM user_days WHERE day BETWEEN ? AND ? AND kind = 'cards' AND n > 0)"
        " ORDER BY joined, user_id", (start, first_day, last_day)).fetchall())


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
    return _users(_db.execute(
        f"SELECT * FROM users WHERE {_OWED_INVITE} ORDER BY user_id").fetchall())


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
        f"SELECT kind, SUM(n) n FROM user_days WHERE day BETWEEN ? AND ? AND {_PEOPLE}"
        " GROUP BY kind", (first_day, last_day))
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
    """Dedup candidates, newest first — the most likely match is the most recent.
    With the facts the retelling leaves out, which tell two of them apart
    (dedup.apart): the client, the pay in dollars and a vacancy's company."""
    side, args = _side(tiers)
    return _db.execute(
        "SELECT id, norm, client, json_extract(payload, '$.budget_usd') AS pay,"
        " json_extract(payload, '$.company') AS company"
        f" FROM orders WHERE created_at > ? AND {_NOT_BLOCKED}{side}"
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


def order_by_hash(text_hash: str, window: int, tiers: tuple[str, ...] | None = None,
                  author: str | None = None) -> int | None:
    """The order this exact message already produced, if it is still in window
    and its author is not blocked.

    Not one by another `author` (Post.author_key) of the same platform: the
    same words from two people are two posts when the contact is whoever
    wrote them («пишите в лс»). An order whose author is not known, or is
    of another platform, whose ids say nothing of this one's, still is."""
    if not text_hash:
        return None
    side, args = _side(tiers)
    if author:
        platform = author.split(":", 1)[0] + ":"
        side += (" AND (json_extract(payload, '$.author.key') IS NULL"
                 " OR json_extract(payload, '$.author.key') = ?"
                 " OR substr(json_extract(payload, '$.author.key'), 1, ?) <> ?)")
        args = (*args, author, len(platform), platform)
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


# --- a feed's country ---------------------------------------------------------

def set_feed_country(source: str, country: str | None, by: int | None = None,
                     by_name: str | None = None) -> bool:
    """Set the country of the feed `source` as an admin does — an ISO 3166-1
    alpha-2 code, or "" for none, whatever its posts say — or, with None,
    forget it and leave it to them. True when that changed anything."""
    if country is None:
        cur = _db.execute("DELETE FROM feed_countries WHERE source = ?", (source,))
    else:
        cur = _db.execute(
            "INSERT INTO feed_countries (source, country, by, by_name, at) VALUES (?,?,?,?,?) "
            "ON CONFLICT (source) DO UPDATE SET country = excluded.country, by = excluded.by, "
            "by_name = excluded.by_name, at = excluded.at "
            "WHERE country != excluded.country OR by IS NULL",
            (source, country, by, by_name, now()),
        )
    _db.commit()
    return cur.rowcount > 0


def learn_feed_country(source: str, country: str) -> None:
    """The country the feed's own posts gave away, "" for none: never over
    what an admin set."""
    if country:
        _db.execute(
            "INSERT INTO feed_countries (source, country, at) VALUES (?,?,?) "
            "ON CONFLICT (source) DO UPDATE SET country = excluded.country, at = excluded.at "
            "WHERE by IS NULL AND country != excluded.country", (source, country, now()))
    else:
        _db.execute("DELETE FROM feed_countries WHERE source = ? AND by IS NULL", (source,))
    _db.commit()


def feed_country(source: str) -> str | None:
    """The country /geo set for `source` or its posts gave away, or None."""
    row = _db.execute("SELECT country FROM feed_countries WHERE source = ?",
                      (source,)).fetchone()
    return row["country"] or None if row else None


def feed_posts(source: str, limit: int = 3000) -> list[tuple[str, str, str | None]]:
    """The newest `limit` posts the journal has from `source`, the oldest
    first, as facts.country_of_feed reads them: who wrote it — its own id when
    nobody is known — the text, and the country stage 2 read in it."""
    return [tuple(row) for row in _db.execute(
        "SELECT who, text, country FROM (SELECT id,"
        " COALESCE(json_extract(post, '$.author_id'), external_id) AS who,"
        " json_extract(post, '$.text') AS text,"
        " json_extract(stage2, '$.answer.country') AS country"
        " FROM journal WHERE source = ? ORDER BY id DESC LIMIT ?) ORDER BY id",
        (source, limit))]


def posts_near(platform: str, author_id: str | None) -> list[tuple[str | None, str]]:
    """(author_id, text) of what the journal has of `platform` that tells
    whether this author is a bot (bots.judge): every post of theirs, and those
    of others that stage 2 read. All that others wrote would be thirty times
    the text to compare, and a copy of an order reads as an order too."""
    return [tuple(row) for row in _db.execute(
        "SELECT json_extract(post, '$.author_id') AS who, json_extract(post, '$.text')"
        " FROM journal WHERE source >= ? AND source < ? AND post IS NOT NULL"
        " AND (outcome IN ('order', 'dup', 'rejected', 'not_order')"
        " OR json_extract(post, '$.author_id') = ?)",
        # Every source of the platform, by the index: ";" is the next after ":".
        (f"{platform}:", f"{platform};", author_id))]


def feed_countries() -> dict[str, dict]:
    """{source: {country, by, by_name, at}} for every feed with a country."""
    return {row["source"]: dict(row)
            for row in _db.execute("SELECT * FROM feed_countries ORDER BY source")}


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
        if outbox_id is not None and chat_id > 0 and _db.execute(
                "SELECT 1 FROM users WHERE user_id = ?", (chat_id,)).fetchone() is None:
            # Its reader was erased (forget) while it was in the air: nothing
            # of them is written down, and its row, gone with them, stays gone.
            _db.execute("DELETE FROM outbox WHERE id = ?", (outbox_id,))
            return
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
               order_id: int | None = None, body: dict | None = None,
               not_before: float = 0) -> int:
    """Owe each of `chat_ids` a message, in one transaction: the card of
    `order_id`, or `body` ({"text": html}). A card is owed once per chat and
    never to a chat it reached already. `batch` is what takes turns with the
    other batches of its priority — an order's cards, one user's sample, one
    broadcast. `not_before`: not sent before then (a plan's delay). How many
    rows were added; the sender is woken by the caller."""
    at = time.time()
    with _db:
        if order_id is None:
            cur = _db.executemany(
                "INSERT INTO outbox (chat_id, priority, batch, body, at, not_before)"
                " VALUES (?,?,?,?,?,?)",
                [(c, priority, batch, json.dumps(body or {}, ensure_ascii=False), at, not_before)
                 for c in chat_ids])
        else:
            cur = _db.executemany(
                "INSERT OR IGNORE INTO outbox (chat_id, priority, batch, order_id, at, not_before)"
                " SELECT ?,?,?,?,?,? WHERE NOT EXISTS"
                " (SELECT 1 FROM deliveries WHERE order_id = ? AND chat_id = ?)",
                [(c, priority, batch, order_id, at, not_before, order_id, c) for c in chat_ids])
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


def outbox_chat(row_id: int) -> int | None:
    """The chat an outbox row is for now: a group's moves with its chat id
    (group_migrate) while the sender may hold the row as it was read."""
    row = _db.execute("SELECT chat_id FROM outbox WHERE id = ?", (row_id,)).fetchone()
    return row[0] if row else None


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
    """Where an order's card went: the readers who have it — users, and
    the Team groups — the ones still to be sent it, and the ones it was
    given up on. A delivery to any other group is the old team feed's."""
    sent = _db.execute(
        "SELECT COUNT(*) FROM deliveries WHERE order_id = ?"
        " AND (chat_id > 0 OR chat_id IN (SELECT chat_id FROM groups))",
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
