"""scripts/dump_all.py: telling a lost post from one the bot read.

Run through test_pipeline.py at the repo root.
"""

import asyncio
import contextlib
import json
import pathlib
import sqlite3
import time
from datetime import UTC, datetime

from src.tgparser.core.models import Post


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


def test_the_dump_reads_every_subreddit_back_a_week_under_the_floor():
    """Reddit serves a listing a thousand entries deep, and two hundred
    subreddits in one URL are hours of it: the check reads them in groups, and
    a group that hits the floor before the week is split until every one
    reaches it. A post of the week nobody read is missed, whichever it was."""
    import importlib.util
    import tempfile
    import types

    spec = importlib.util.spec_from_file_location(
        "dump_all", pathlib.Path(__file__).parent.parent / "scripts" / "dump_all.py")
    dump = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(dump)
    from src.tgparser.sources.reddit import adapter as rd
    from src.tgparser.sources.reddit import rss

    now = int(time.time())
    # Two busy subreddits, a post every 12 minutes for 8 days, and ten quiet ones.
    names = ["a1", "a2"] + [f"q{i}" for i in range(10)]
    posts = {name: [now - k * (720 if name.startswith("a") else 86400 // 2)
                    for k in range(960 if name.startswith("a") else 16)] for name in names}
    asked = []

    class Listing:
        def __init__(self, subs, **kw):
            self.subreddits = tuple(subs)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            pass

        async def entries(self, after=""):
            asked.append(len(self.subreddits))
            rows = sorted(((at, f"t3_{name}{k}", name) for name in self.subreddits
                           for k, at in enumerate(posts[name])), reverse=True)[:1000]
            ids = [row[1] for row in rows]
            start = ids.index(after) + 1 if after else 0
            return [{"id": i, "title": "t", "body": "b", "subreddit": name,
                     "created_utc": datetime.fromtimestamp(at, UTC).isoformat(),
                     "author": "/u/x", "permalink": f"/r/{name}/comments/{i[3:]}/"}
                    for at, i, name in rows[start:start + 100]]

    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.execute("CREATE TABLE reddit_subs (name TEXT, added_at INT)")
    db.executemany("INSERT INTO reddit_subs VALUES (?, ?)", [(n, now - 30 * 86400) for n in names])
    db.execute("CREATE TABLE seen (source TEXT, external_id TEXT, at INT)")
    db.execute("CREATE TABLE reddit_read (id INT, at INT)")
    db.execute("INSERT INTO reddit_read VALUES (1, ?)", (now - 600,))
    # The bot read everything but one busy post four days ago.
    known = dump.Known(seen={f"reddit:{n}": {f"{n}{k}" for k in range(len(posts[n]))
                                             if (n, k) != ("a2", 480)} for n in names},
                       horizon=now - 6 * 86400, made=now)
    saved = rss.Reddit, rd.REQUEST_GAP, dump.GROUP_POSTS
    # Every subreddit packed into one group, as a bot with no claims would guess.
    rss.Reddit, rd.REQUEST_GAP, dump.GROUP_POSTS = Listing, 0, 10**6
    try:
        with tempfile.TemporaryDirectory() as tmp:
            args = types.SimpleNamespace(days=7, reddit_pages=15, reddit_sub=None)
            with contextlib.redirect_stdout(None):
                report = asyncio.run(dump._reddit(known, db, args, pathlib.Path(tmp)))
            rows = [json.loads(line) for line in open(f"{tmp}/reddit.jsonl")]
    finally:
        rss.Reddit, rd.REQUEST_GAP, dump.GROUP_POSTS = saved
    week = sum(at >= now - 7 * 86400 for times in posts.values() for at in times)
    assert len(rows) == week and report["incomplete"] == [], report
    missed = [r for r in rows if r["prod"] == "missed"]
    assert [r["external_id"] for r in missed] == ["a2480"], missed
    assert max(asked) == len(names) and min(asked) == 1, "split down to the busy ones alone"
