"""The database: migrations and retention.

Run through test_pipeline.py at the repo root.
"""

import json
import sqlite3

from src.tgparser.core import pipeline, store
from src.tgparser.delivery import telegram as bot
from src.tgparser.sources.telegram import adapter as reader
from tests.helpers import ORDER, other_database, plain_all, post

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
            assert "pitched" in store._columns("orders"), "the old shared mark's column"
            assert store.mark(1, 5, True, ["pitched"]) is True and store.marked(1, 5)
            today = store.day()
            assert store.stats_between(today, today)["reddit:old"]["pitched"] == 1
            assert store.user_numbers(5, today, today) == {"pitched": 1}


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


# Production's tables as the team's feed left them, before the product took
# out the score, the drafts, the profile and the group topics.
TEAM_FEED_SCHEMA = """
CREATE TABLE seen (source TEXT NOT NULL, external_id TEXT NOT NULL, at INTEGER NOT NULL,
                   PRIMARY KEY (source, external_id)) WITHOUT ROWID;
CREATE TABLE subscribers (user_id INTEGER PRIMARY KEY, added_at INTEGER NOT NULL);
CREATE TABLE targets (chat_id INTEGER NOT NULL, thread_id INTEGER NOT NULL DEFAULT 0,
                      title TEXT, added_at INTEGER NOT NULL,
                      kind TEXT NOT NULL DEFAULT 'orders', PRIMARY KEY (chat_id, thread_id));
CREATE TABLE orders (id INTEGER PRIMARY KEY AUTOINCREMENT, norm TEXT NOT NULL,
                     payload TEXT NOT NULL, links TEXT NOT NULL, created_at INTEGER NOT NULL,
                     text_hash TEXT, client TEXT, text TEXT, pitched TEXT);
CREATE TABLE deliveries (order_id INTEGER NOT NULL, chat_id INTEGER NOT NULL,
                         thread_id INTEGER NOT NULL DEFAULT 0, message_id INTEGER NOT NULL,
                         PRIMARY KEY (order_id, chat_id, thread_id));
CREATE TABLE blocked (author TEXT PRIMARY KEY, name TEXT, by INTEGER NOT NULL, by_name TEXT,
                      at INTEGER NOT NULL, order_id INTEGER);
CREATE TABLE stats (day TEXT NOT NULL, source TEXT NOT NULL, kind TEXT NOT NULL,
                    n INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (day, source, kind)) WITHOUT ROWID;
CREATE TABLE journal (id INTEGER PRIMARY KEY, source TEXT NOT NULL, external_id TEXT NOT NULL,
                      at INTEGER NOT NULL, updated INTEGER NOT NULL, outcome TEXT NOT NULL,
                      reason TEXT, note TEXT, post TEXT, stage1 TEXT, stage2 TEXT,
                      order_id INTEGER, dup TEXT, tries INTEGER NOT NULL DEFAULT 0,
                      score TEXT, reply TEXT, card TEXT, UNIQUE (source, external_id));
"""


def test_a_database_from_the_team_s_feed_opens_with_everything_in_it():
    """Production's database as the team's feed left it — bound topics, an
    order that was scored and drafted for and marked «Отписал», one an older
    filter hid, the counters nothing writes now, a blocked author, the
    journal's score and draft — opens, and nothing in it is lost or rewritten.
    The topics are left where they are and never read."""
    import tempfile

    feed, now, today = "telegram:-1005", store.now(), store.day()
    mark = {"by": 5, "name": "Ops", "at": now, "source": feed, "day": today}
    scored = dict(ORDER, tier="a", source=feed, score={"n": 5, "summary": "ядро"},
                  reply="Hi there! I'm Artem.")
    hidden = dict(ORDER, role="Вакансия ниже порога", tier="v", reject="vacancy", source=feed,
                  hidden="оценка 2 из 5", unjudged=True)
    with tempfile.TemporaryDirectory() as tmp:
        path = f"{tmp}/team-feed.db"
        old = sqlite3.connect(path)
        old.executescript(TEAM_FEED_SCHEMA)
        old.execute("INSERT INTO subscribers VALUES (4001, ?)", (now,))
        old.executemany("INSERT INTO targets VALUES (?,?,?,?,?)", [
            (-1005, 7, "Команда / Заказы", now, "orders"),
            (-1006, 3, "Команда / Вакансии", now, "vacancies"),
        ])
        for norm, payload, pitched, text_hash in (("scored", scored, mark, "h-scored"),
                                                  ("hidden", hidden, None, "h-hidden")):
            old.execute(
                "INSERT INTO orders (norm, payload, links, created_at, text_hash, client, text,"
                " pitched) VALUES (?,?,?,?,?,?,?,?)",
                (norm, json.dumps(payload, ensure_ascii=False), '["https://t.me/c/5/1"]', now,
                 text_hash, None, "текст заказа", json.dumps(pitched) if pitched else None))
        old.execute("INSERT INTO deliveries VALUES (1, -1005, 7, 11)")
        old.execute("INSERT INTO blocked VALUES ('telegram:42', '@spam_bot', 7, 'Ops', ?, 1)",
                    (now,))
        counters = {"seen": 9, "passed": 4, "orders": 1, "vacancies": 1, "hidden": 1,
                    "replies": 1, "pitched": 1, "failed": 1}
        old.executemany("INSERT INTO stats VALUES (?,?,?,?)",
                        [(today, feed, kind, n) for kind, n in counters.items()])
        old.execute(
            "INSERT INTO journal (source, external_id, at, updated, outcome, order_id, score,"
            " reply, card) VALUES (?,?,?,?,?,?,?,?,?)",
            (feed, "1", now, now, "order", 1, json.dumps({"model": "m", "result": {"n": 5}}),
             json.dumps({"model": "m", "text": "Hi there!"}), json.dumps({"topics": 1, "dms": 1})))
        old.commit()
        old.close()

        with other_database(path):
            db = store.conn()
            assert [tuple(r) for r in db.execute(
                "SELECT chat_id, thread_id, kind FROM targets ORDER BY chat_id")] == \
                [(-1006, 3, "vacancies"), (-1005, 7, "orders")], "the topics, rows and all"
            assert bot._destinations({"tier": "a"}) == [], \
                "and nothing is sent to them, nor yet to the old feed's subscriber"
            old_reader = store.user(4001)
            assert old_reader is not None and old_reader.legacy and old_reader.joined == now, \
                "who is carried over as a user, from when they subscribed"
            assert not old_reader.set_up and [u.id for u in store.to_invite()] == [4001], \
                "with setup ahead of them, and the invitation to it owed"
            orders = {r["norm"]: store.get_order(r["id"]) for r in db.execute(
                "SELECT id, norm FROM orders")}
            assert len(store.last_orders(5)) == 2, "/last finds both"
            assert json.loads(orders["scored"]["payload"]) == scored, "the payload as it was"
            assert json.loads(orders["scored"]["pitched"]) == mark, \
                "and the shared mark an older version put on it, still readable"
            assert not store.marked(orders["scored"]["id"], 5), "though nobody's own mark"
            assert store.list_deliveries(orders["scored"]["id"]), "and where it went"
            assert store.blocked("telegram:42")["name"] == "@spam_bot"
            assert store.stats_between(today, today)[feed] == counters, "every counter"
            said = store.journal_row(feed, "1")
            assert json.loads(said["score"])["result"] == {"n": 5} and \
                json.loads(said["reply"])["text"] == "Hi there!", "the journal's history"

            card = bot.render(scored, ["https://t.me/c/5/1"], orders["scored"]["text"])
            assert "Ops" not in card and "Hi there" not in card, \
                "a card shows nobody's mark, and no draft"
            assert "🙈 <i>Не доставлено: оценка 2 из 5</i>" in bot.render(hidden, []), \
                "/last says why an older version kept it from every chat"
            report = plain_all(bot.render_stats(
                "Итоги", store.stats_between(today, today), {feed: "Команда"},
                store.order_payloads(today, today), {}))
            assert "скрыто фильтром 1" in report and "черновиков 1" in report, report
            assert "не доставлено 1" in report, "old counters still read, under their names"

            # Neither order is a fold target: one an older filter hid, and one
            # stored before niches were, which reaches nobody now — folded
            # into it, a repost would reach nobody too. Each gets a card.
            assert store.order_by_hash("h-hidden", 86400, ("v",)) is None
            assert store.order_by_hash("h-scored", 86400, ("a",)) is None
            fresh = store.insert_order("fresh", dict(ORDER, tier="a"), ["l"], "h-fresh")
            assert store.get_order(fresh) is not None, "and new orders go in as before"

