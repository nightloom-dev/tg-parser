"""The database: migrations and retention.

Run through test_pipeline.py at the repo root.
"""

import json
import sqlite3

from src.tgparser.core import pipeline, store
from src.tgparser.sources.telegram import adapter as reader
from tests.helpers import other_database, post

LEGACY_SCHEMA = """
CREATE TABLE seen (tg_id INTEGER NOT NULL, msg_id INTEGER NOT NULL,
                   at INTEGER NOT NULL, PRIMARY KEY (tg_id, msg_id));
CREATE TABLE stats (day TEXT NOT NULL, tg_id INTEGER NOT NULL, kind TEXT NOT NULL,
                    n INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (day, tg_id, kind));
"""


def test_orders_from_before_the_mark_take_one():
    """A database whose orders table never had the column gets it on start."""
    import sqlite3
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        path = f"{tmp}/old.db"
        old = sqlite3.connect(path)
        old.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY AUTOINCREMENT, norm TEXT NOT NULL,"
                    " payload TEXT NOT NULL, links TEXT NOT NULL, created_at INTEGER NOT NULL,"
                    " text_hash TEXT, client TEXT, text TEXT)")
        old.execute("INSERT INTO orders (norm, payload, links, created_at) VALUES (?,?,?,?)",
                    ("n", json.dumps({"source": "reddit:old"}), "[]", store.now()))
        old.commit()
        old.close()
        with other_database(path):
            assert store.last_orders(1)[0]["pitched"] is None
            assert store.pitch(1, {"by": 5, "name": "Ops", "at": store.now()}) is True
            today = store.day()
            assert store.stats_between(today, today)["reddit:old"]["pitched"] == 1


def test_the_first_queue_is_migrated_not_crashed_on():
    """The queue as the first fix wrote it had no stage and no order id, and
    `CREATE TABLE IF NOT EXISTS` would have left it that way: the first query
    for either column would have killed the process on every start."""
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        path = f"{tmp}/first-queue.db"
        first = sqlite3.connect(path)
        first.executescript("""
            CREATE TABLE pending (
                id INTEGER PRIMARY KEY, source TEXT NOT NULL, external_id TEXT NOT NULL,
                post TEXT NOT NULL, at INTEGER NOT NULL, UNIQUE (source, external_id));
        """)
        first.execute("INSERT INTO pending (source, external_id, post, at) VALUES (?,?,?,?)",
                      ("old:feed", "1", pipeline._dump(post("old:feed", "1", "t", "u")), store.now()))
        first.commit()
        first.close()
        with other_database(path):
            assert [r["id"] for r in store.pending(10)] == [1], "still queued, at stage 0"
            assert store.due_past_stage_1(set()) == []
            assert store.next_due(stage=1) is None


def test_seen_survives_the_move_to_source_keys():
    """The migration that matters: without it, the first start after the upgrade
    replays every message still in the ledger into the feed."""
    import sqlite3
    import tempfile

    today = store.day()
    with tempfile.TemporaryDirectory() as tmp:
        path = f"{tmp}/legacy.db"
        legacy = sqlite3.connect(path)
        legacy.executescript(LEGACY_SCHEMA)
        legacy.execute("INSERT INTO seen VALUES (?,?,?)", (-1001234, 42, store.now()))
        legacy.execute("INSERT INTO stats VALUES (?,?,?,?)", (today, -1001234, "seen", 7))
        legacy.execute("INSERT INTO stats VALUES (?,?,?,?)", ("2026-01-01", 0, "recap", 1))
        legacy.commit()
        legacy.close()

        with other_database(path):
            assert store.claim("telegram:-1001234", "42") is False, \
                "an already-processed message must not be delivered a second time"
            assert store.claim("telegram:-1001234", "43") is True, "new ones still get through"
            assert store.stats_between(today, today)["telegram:-1001234"]["seen"] == 7, \
                "yesterday's numbers survive under the new key"
            assert store.claim_recap("2026-01-01") is False, \
                "and so does the bookkeeping row that stops a recap being sent twice"
            # Running it again must change nothing.
            store.connect()
            assert store.claim("telegram:-1001234", "42") is False


def test_a_migration_killed_half_way_starts_over():
    """A crash between the rename and the copy used to leave the database
    looking unmigrated-but-empty, and the next start replayed the whole backlog
    into the feed. The rename has to be undone, not skipped."""
    import sqlite3
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        path = f"{tmp}/interrupted.db"
        legacy = sqlite3.connect(path)
        legacy.executescript(LEGACY_SCHEMA)
        legacy.executemany("INSERT INTO seen VALUES (?,?,?)",
                           [(-1005, i, store.now()) for i in range(30)])
        # Exactly what a SIGKILL after `ALTER TABLE seen RENAME TO seen_v1`
        # leaves behind, with a partial copy in the new table.
        legacy.execute("ALTER TABLE seen RENAME TO seen_v1")
        legacy.execute("CREATE TABLE seen (source TEXT, external_id TEXT, at INTEGER)")
        legacy.execute("INSERT INTO seen VALUES ('telegram:-1005','0',?)", (store.now(),))
        legacy.commit()
        legacy.close()

        with other_database(path):
            replayed = [i for i in range(30) if store.claim("telegram:-1005", str(i))]
            assert replayed == [], f"{len(replayed)} messages would be replayed into the feed"
            assert store.claim("telegram:-1005", "30") is True, "and new ones still get through"
            tables = {r["name"] for r in store.conn().execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            assert "seen_v1" not in tables, "the half-migrated leftovers are cleaned up"


def test_retention_is_the_core_s_job_not_one_source_s():
    """prune_seen used to run off the Telegram sweep loop, so a deployment
    reading anything else never pruned at all."""
    import inspect
    import tempfile

    assert hasattr(store, "prune_loop"), "the core owns its own retention schedule"
    assert "prune_seen" not in inspect.getsource(reader.TelegramSource._sweep_loop), \
        "the Telegram sweep must no longer prune tables it does not own"

    with tempfile.TemporaryDirectory() as tmp:
        path = f"{tmp}/retention.db"
        with other_database(path):
            assert store.claim("reddit:forhire", "old") is True
            order_id = store.insert_order("retention fixture", {"role": "x"}, ["l"])
            store.record_delivery(order_id, 1, 0, 5)
            store.conn().execute("UPDATE seen SET at = at - ?", (30 * 86400,))
            store.conn().execute("UPDATE orders SET created_at = created_at - ?", (30 * 86400,))
            store.conn().commit()

            store.prune_seen()
            assert store.claim("reddit:forhire", "old") is True, \
                "a claim older than the window is dropped, so the post could be seen again"
            assert store.recent_orders(10 ** 9) == [], "and the stale order goes with it"
            assert store.list_deliveries(order_id) == [], \
                "deliveries whose order is gone must not pile up"
