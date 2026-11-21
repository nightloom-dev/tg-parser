"""scripts/dump_all.py: telling a lost post from one the bot read.

Run through test_pipeline.py at the repo root.
"""

import asyncio
import contextlib
import json
import pathlib
import sqlite3
import time

from src.tgparser.core.models import Post
from src.tgparser.sources.reddit import adapter as rd
from src.tgparser.sources.reddit import arctic
from tests.helpers import archived, patched


def test_the_dump_tells_a_lost_post_from_one_the_bot_read():
    """scripts/dump_all.py is what says no order was lost, so the worst bug it
    can have is calling a post read that nobody judged: given up, a row left
    at `passed`, a Reddit post skipped as too old. And a mailbox that drops
    the connection keeps what was read; a renumbered one reads as missed."""
    import imaplib
    import importlib.util
    import types

    spec = importlib.util.spec_from_file_location(
        "dump_all", pathlib.Path(__file__).parent.parent / "scripts" / "dump_all.py")
    dump = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(dump)
    from src.tgparser.sources.mail import adapter as mail

    now = int(time.time())
    known = dump.Known(
        orders={"u/o": (5, "b"), "u/board": (9, "a")}, tiers={5: "b", 9: "a", 7: "a"},
        seen={"s": {"seen"}}, queued={"s": {"q"}}, horizon=now - 86400,
        journal={("s", "j"): ("stage1", None, None), ("s", "sk"): ("skipped", "before_added", None),
                 ("s", "old"): ("skipped", "too_old", None), ("s", "gu"): ("gave_up", None, None),
                 ("s", "st"): ("passed", None, None), ("s", "q"): ("passed", None, None),
                 ("s", "o2"): ("dup", None, 7), ("s", "b2"): ("stage1", None, None)})

    def prod(ext, url="u/x", at=now, floor=0, unread=False):
        return dump._prod(known, "s", ext, url, at, floor, unread)["prod"]

    assert prod("x", "u/o") == "order" and prod("o2") == "order" and prod("q") == "queued"
    assert prod("old") == prod("gu") == prod("st") == "lost", "never judged is not rejected"
    assert prod("sk") == "skipped" and prod("j", at=0) == "rejected" and prod("seen") == "rejected"
    assert prod("b2", "u/board") == "rejected", "its own row beats a link other posts share"
    assert prod("new", at=now - 2 * 86400) is None and prod("new", floor=now + 1) is None
    assert prod("new", unread=True) == "unread" and prod("new") == "missed"

    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.execute("CREATE TABLE mail_state (key TEXT, value TEXT)")
    db.executemany("INSERT INTO mail_state VALUES (?,?)",
                   [("last_uid", "10"), ("uidvalidity", "1"), (mail.LI_SINCE, str(now))])
    db.execute("CREATE TABLE stats (day TEXT, source TEXT, kind TEXT, n INT)")
    db.execute("INSERT INTO stats VALUES ('2000-01-01', 'mail:n8n', 'letters', 1)")
    feed = types.SimpleNamespace(source="mail:n8n")

    def topic(ext):
        return Post(source="mail:n8n", external_id=ext, text="t", url=f"https://f/t/{ext}",
                    created_at=now - 60)

    letters = {5: ("ok", feed, [topic("41")]), 6: ("reply", feed, []), 7: ("foreign", None, []),
               11: ("ok", feed, [topic("42")]), 12: None}
    validity = [b"1"]

    class Box:
        def __init__(self, *a, **kw):
            pass

        def login(self, *a):
            pass

        def select(self, *a, **kw):
            return "OK", [b"5"]

        def response(self, name):
            return name, list(validity)

        def uid(self, cmd, *a):
            if cmd == "SEARCH":
                return "OK", [b" ".join(str(u).encode() for u in letters)]
            if letters[int(a[0])] is None:
                raise imaplib.IMAP4.abort("socket error: EOF")
            return "OK", [(b"x", a[0].encode())]

        def logout(self):
            pass

    def read():
        report, rows = dump._mail(dump.Known(horizon=now - 86400), db,
                                  types.SimpleNamespace(days=7))
        return report, {r.get("external_id") or r["verdict"]: r["prod"] for r in rows}

    saved = imaplib.IMAP4_SSL, mail.examine, mail.USER, mail.PASSWORD
    imaplib.IMAP4_SSL, mail.USER, mail.PASSWORD = Box, "u", "p"
    mail.examine = lambda raw: letters[int(raw)]
    try:
        report, got = read()
        assert got == {"41": "missed", "reply": "headers", "42": "unread"}, got
        assert "at uid 12" in report["error"], "a dropped connection keeps the letters before it"
        validity[0] = b"2"
        report, got = read()
        assert report["renumbered"] and got["42"] == "missed", "renumbered: never to be read"
    finally:
        imaplib.IMAP4_SSL, mail.examine, mail.USER, mail.PASSWORD = saved


def test_the_dump_reads_every_subreddit_back_a_week_out_of_the_archive():
    """Every subreddit read a week back out of the archive the bot reads, a
    hundred posts a page. A post of the week nobody read is missed, one
    written since the bot last read its subreddit unread, and a hidden one says
    why. A subreddit the archive failed is left for the next run with the same
    -o, which reads it alone; one cut short by --reddit-pages is said to be."""
    import importlib.util
    import tempfile
    import types

    spec = importlib.util.spec_from_file_location(
        "dump_all", pathlib.Path(__file__).parent.parent / "scripts" / "dump_all.py")
    dump = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(dump)

    now = int(time.time())
    # Two busy subreddits, a post every 12 minutes for 8 days, and ten quiet ones.
    names = ["a1", "a2"] + [f"q{i}" for i in range(10)]
    posts = {name: [now - k * (720 if name.startswith("a") else 86400 // 2)
                    for k in range(960 if name.startswith("a") else 16)] for name in names}
    held = {("q0", 3)}
    asked: list[tuple[str, int]] = []
    failing: list[str] = []

    class Archive:
        def __init__(self, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            pass

        async def posts(self, sub, after, limit=100):
            asked.append((sub, after))
            if sub in failing:
                failing.remove(sub)
                raise arctic.ArchiveError("HTTP 422: Timeout", kind="busy", status=422)
            rows = sorted((at, k) for k, at in enumerate(posts[sub]) if at > after)[:limit]
            return [arctic.row(archived(f"{sub}{k}", sub, at,
                                        removed="reddit" if (sub, k) in held else None))
                    for at, k in rows]

    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.execute("CREATE TABLE reddit_subs (name TEXT, added_at INT)")
    db.executemany("INSERT INTO reddit_subs VALUES (?, ?)", [(n, now - 30 * 86400) for n in names])
    db.execute("CREATE TABLE reddit_cursor (name TEXT, at INT)")
    # a1 read up to two hours ago; the rest have no cursor yet, and start where
    # the Atom reader stopped ten minutes ago.
    db.execute("INSERT INTO reddit_cursor VALUES ('a1', ?)", (now - 7200,))
    db.execute("CREATE TABLE reddit_read (id INT, at INT)")
    db.execute("INSERT INTO reddit_read VALUES (1, ?)", (now - 600,))
    # The bot read everything but one busy post four days ago, and the newest
    # two hours of a1.
    unread = {k for k, at in enumerate(posts["a1"]) if at >= now - 7200 - rd.LOOKBACK}
    known = dump.Known(seen={f"reddit:{n}": {f"{n}{k}" for k in range(len(posts[n]))
                                             if (n, k) != ("a2", 480)
                                             and not (n == "a1" and k in unread)}
                             for n in names},
                       horizon=now - 6 * 86400, made=now)

    def run(tmp, **more):
        args = types.SimpleNamespace(**{"days": 7, "reddit_pages": 15, "reddit_sub": None,
                                        **more})
        with contextlib.redirect_stdout(None):
            report = asyncio.run(dump._reddit(known, db, args, pathlib.Path(tmp)))
        return report, [json.loads(line) for line in open(f"{tmp}/reddit.jsonl")]

    with patched(arctic, "Archive", Archive), tempfile.TemporaryDirectory() as tmp:
        failing.append("q5")
        report, rows = run(tmp)
        assert report["incomplete"] == [{"sub": "q5", "stopped": "error: HTTP 422: Timeout"}]
        assert not any(r["source"] == "reddit:q5" for r in rows)
        asked.clear()
        report, rows = run(tmp)
        assert {sub for sub, _ in asked} == {"q5"}, "the rest were read the first time"
        assert report["incomplete"] == [] and report["subreddits"] == len(names), report
        assert asked[0] == ("q5", now - 7 * 86400 - 1)

        week = sum(at >= now - 7 * 86400 for times in posts.values() for at in times)
        assert len(rows) == week == report["posts"], (len(rows), week, report)
        assert len({(r["source"], r["external_id"]) for r in rows}) == week, "each one once"
        by = {r["external_id"]: r for r in rows}
        assert [r["external_id"] for r in rows if r["prod"] == "missed"] == ["a2480"]
        assert {r["external_id"] for r in rows if r["prod"] == "unread"} == \
            {f"a1{k}" for k in unread}
        assert by["q03"]["hidden"] == "reddit" and by["q04"]["hidden"] is None

    with patched(arctic, "Archive", Archive), tempfile.TemporaryDirectory() as tmp:
        failing.append("q1")
        report, rows = run(tmp, reddit_pages=2, reddit_sub=["r/a1", "r/q1"])
        assert report["subreddits"] == 2 and len(rows) == 199, \
            "two pages, the second from the second of the first one's last post"
        cut = {"sub": "a1", "stopped": "pages", "pages": 2}
        assert report["incomplete"] == [cut, {"sub": "q1", "stopped": "error: HTTP 422: Timeout"}]
        # Resumed a day later: the same window, and a1 still said to be cut short.
        known.made += 86400
        # A run that stopped after a1's rows and before it was marked done.
        done = pathlib.Path(tmp) / "reddit-done.json"
        done.write_text(json.dumps(dict(json.loads(done.read_text()), done=[])))
        report, rows = run(tmp, reddit_pages=2, reddit_sub=["r/a1", "r/q1"])
        assert report["incomplete"] == [cut], report
        assert report["since"] == now - 7 * 86400
        quiet = sum(at >= now - 7 * 86400 for at in posts["q1"])
        assert len(rows) == report["posts"] == 199 + quiet, "each row once, read twice or not"
        known.made -= 86400


def test_the_dump_names_a_secret_setting_without_its_value():
    """manifest.json, in the archive the docs say to copy off the box, has
    every setting .env.example knows with its value, a secret's by name only.
    The heartbeat's address is its only key and an off-box copy step may hold
    one inline, and neither name matched the list of secrets, so both went in
    clear (R16-001). A URL or a command is held back whatever it is called, so
    the next such setting is safe before anyone adds its name."""
    import importlib.util
    import os
    from unittest import mock

    spec = importlib.util.spec_from_file_location(
        "dump_all", pathlib.Path(__file__).parent.parent / "scripts" / "dump_all.py")
    dump = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(dump)

    secret = {
        "HEARTBEAT_URL": "https://hc-ping.com/FAKE-UUID-0000",
        "BACKUP_COMMAND": 'rclone copy "$1" offsite:x && curl -fsS https://hc-ping.com/FAKE-UUID-1111',
        "BOT_TOKEN": "123456:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw",
        # Settings nobody has listed as secret, holding what the two above do.
        "SWEEP_INTERVAL": "https://example.com/hook?key=FAKE-2222",
        "MAIL_FOLDER": "INBOX; curl https://example.com/FAKE-3333",
    }
    shown = {"SOURCES": "telegram,mail", "RECAP_TZ": "Europe/Moscow",
             "MAIL_FORUM_DKIM": "n8n:n8n.io,make:make.com", "BACKUP_KEEP": "14",
             "MODEL_CHEAP": "nim:meta/llama-3.1-8b-instruct,openrouter:qwen/qwen3:free"}
    with mock.patch.dict(os.environ, {**secret, **shown}):
        config, named = dump._config()
    assert not set(secret) & set(config), config
    assert "FAKE" not in json.dumps({"config": config, "secrets_set": named}), \
        "not a word of any of them"
    assert set(secret) <= set(named), "each named as set, so the run still says it was"
    assert all(config[name] == value for name, value in shown.items()), \
        "the settings a prompt run is read against are still there"
