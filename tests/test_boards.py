"""The job boards reader.

Run through test_pipeline.py at the repo root.
"""

import asyncio
import contextlib
import importlib
import os
import pathlib
import re
import time
import types
from collections import Counter

import aiohttp

from src.tgparser.core import notify, pipeline, registry, store
from src.tgparser.delivery import telegram as bot
from src.tgparser.sources.boards import adapter as boards
from src.tgparser.sources.boards import boards as board_list
from src.tgparser.sources.boards import feeds
from src.tgparser.sources.boards import store as boards_store
from tests.helpers import drain, journalled, patched

# --- what the boards answer with, trimmed from real answers of 2026-11-18 ----

# CryptoJobsList: no date, the company as dc:creator, the place in media:, and
# its own category links and "Apply here" round the employer's text.
CJL_RSS = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:media="http://search.yahoo.com/mrss/">
<channel><title>Crypto Jobs List</title><link>https://cryptojobslist.com</link><ttl>60</ttl>
<item>
  <title><![CDATA[Senior Backend Engineer]]></title>
  <description><![CDATA[<img class='webfeedsFeaturedVisual' src='https://cryptojobslist.com/api/og/job/x.png' width='480px' />

 <p>Tags: <a href="https://cryptojobslist.com">Web3 Jobs</a> &bull; <a href="https://cryptojobslist.com/backend">Blockchain Backend Jobs</a><strong>Who we are</strong>:<br>Nitra builds fintech for doctors &amp; clinics.<br><ul><li>Node.js &amp; Postgres</li><li></li><li>Budget &lt;$200k</li></ul><strong>Apply here</strong> \xf0\x9f\x91\x89 <a href="https://cryptojobslist.com/jobs/senior-backend-engineer-at-nitra?utm_medium=RSS">Senior Backend Engineer</a></p>]]></description>
  <link>https://cryptojobslist.com/jobs/senior-backend-engineer-at-nitra</link>
  <guid isPermaLink="true">https://cryptojobslist.com/jobs/senior-backend-engineer-at-nitra</guid>
  <dc:creator><![CDATA[nitra]]></dc:creator>
  <media:content url="https://cryptojobslist.com/api/og/job/x.png" medium="image"/>
  <media:canonical>https://cryptojobslist.com/jobs/senior-backend-engineer-at-nitra</media:canonical>
  <media:location><![CDATA[New York, New York, USA]]></media:location>
</item>
</channel></rss>"""

# Remotive: its own fields beside the standard ones, and a date.
REMOTIVE_RSS = b"""<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0" xmlns:dc="http://purl.org/dc/elements/1.1/"><channel><title>Remotive</title>
<item>
  <title>Senior React Full-stack Developer</title>
  <jobId>2087001</jobId>
  <company>Acme Labs</company>
  <location>Europe</location>
  <type>contract</type>
  <guid>https://remotive.com/remote-jobs/software-development/senior-react-2087001</guid>
  <link>https://remotive.com/remote-jobs/software-development/senior-react-2087001</link>
  <pubDate>Sat, 14 Nov 2026 20:33:53 GMT</pubDate>
  <dc:creator>Acme Labs</dc:creator>
  <category>Software Development</category>
  <description>&lt;div&gt;&lt;p&gt;Build our &lt;b&gt;React&lt;/b&gt; front end.&lt;/p&gt;&lt;/div&gt;</description>
</item></channel></rss>"""

# Hashtag Web3: the fields written into the description; one listing with
# nothing else, one with the employer's text after them.
HASHTAG_RSS = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Hashtag Web3 Jobs</title>
<item>
  <title>Director, Trading Platform Engineering at Bullish</title>
  <link>https://hashtagweb3.com/eng821</link>
  <guid isPermaLink="false">hashtagweb3:JR2001288</guid>
  <pubDate>Wed, 18 Nov 2026 03:33:59 GMT</pubDate>
  <description><![CDATA[<p><strong>Company:</strong> Bullish</p>
<p><strong>Position:</strong> Director, Trading Platform Engineering</p>
<p><strong>Location:</strong> Hong Kong</p>
<p><strong>Category:</strong> Web3 / Crypto</p>
<p><a href="https://hashtagweb3.com/eng821">View full job details and apply on Hashtag Web3</a></p>]]></description>
  <category>Web3 / Crypto</category>
</item>
<item>
  <title>Deal Pricing at Stripe</title>
  <link>https://hashtagweb3.com/dp</link>
  <guid isPermaLink="false">hashtagweb3:4729075006</guid>
  <pubDate>Wed, 18 Nov 2026 03:00:00 GMT</pubDate>
  <description><![CDATA[<p><strong>Company:</strong> Stripe</p>
<p><strong>Position:</strong> Deal Pricing</p>
<p><strong>Location:</strong> Remote (US)</p>
<h1><strong>Deal Pricing</strong></h1>
<p>Stripe is a financial infrastructure platform.</p>
<p><a href="https://hashtagweb3.com/dp">View full job details and apply on Hashtag Web3</a></p>]]></description>
</item>
</channel></rss>"""

# Remote OK: the legal notice first, then listings, each closing with the
# paragraph whose tag is the reader's own IP address in base64.
REMOTEOK_JSON = b"""[
 {"last_updated": 1794873629, "legal": "API Terms of Service: Please link back to the URL on Remote OK and mention Remote OK as a source."},
 {"slug": "remote-backend-engineer-clera-1137799", "id": "1137799", "epoch": "1794873629",
  "date": "2026-11-17T00:00:29+00:00", "company": "Clera", "position": "Backend Engineer",
  "tags": ["python", "backend"], "description": "<p>Build the API.</p><br/><br/>Please mention the word **LAVISHLY** and tag RMTYwLjc5LjEwNi4yMzU= when applying to show you read the job post completely (#RMTYwLjc5LjEwNi4yMzU=). This is a beta feature to avoid spam applicants. Companies can search these words to find applicants that read this and see they're human.",
  "location": "", "salary_min": 90000, "salary_max": 120000,
  "url": "https://remoteOK.com/remote-jobs/remote-backend-engineer-clera-1137799",
  "apply_url": "https://remoteOK.com/remote-jobs/remote-backend-engineer-clera-1137799"}
]"""

# web3.career: two strings, then the listings, as its documentation warns.
WEB3CAREER_JSON = b"""["web3.career", "Terms: link to apply_url",
 [{"id": "131313", "title": "Solidity Developer", "company": "Phantom", "location": "",
   "remote": true, "description": "<p>Write <strong>contracts</strong>.</p>",
   "tags": ["solidity", "defi"], "apply_url": "https://web3.career/solidity-developer-phantom/131313?utm_source=api",
   "url": "https://web3.career/solidity-developer-phantom/131313", "salary": "$120k - $150k",
   "postedAt": "2026-11-18 13:03:52 +0000"}]]"""


# --- doubles -----------------------------------------------------------------

def board(key: str, **over) -> board_list.Board:
    """A board of the tests' own, so each test has its rows to itself."""
    fields = dict(label=f"Board {key}", url=f"https://example.org/{key}.rss", form="rss",
                  site="https://example.org")
    fields.update(over)
    return board_list.Board(key=key, **fields)


def listing(item_id: str, age: int | None = 60, **over) -> feeds.Listing:
    """A listing posted `age` seconds ago, or undated with None."""
    fields = dict(title=f"Rust developer {item_id}", url=f"https://example.org/job/{item_id}",
                  company="Acme", location="Remote", body="Build a Rust indexer for our chain.",
                  at=0 if age is None else int(time.time()) - age)
    fields.update(over)
    return feeds.Listing(id=item_id, **fields)


class FakeClient:
    """feeds.Client, minus the network. Its retries are tested on their own."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.asked: list[tuple[str, str, tuple[str, str]]] = []
        self.errors: Counter[str] = Counter()

    async def read(self, board, *, token="", validators=("", "")):
        self.asked.append((board.key, token, validators))
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer


def answer(*listings, validators=("", "")) -> feeds.Answer:
    return feeds.Answer(list(listings), validators)


@contextlib.contextmanager
def alerts():
    sent: list[str] = []

    async def catch(text):
        sent.append(text)
        return True

    with patched(notify, "alert", catch):
        yield sent


@contextlib.contextmanager
def reading(*keys: str, boards_=None, tokens=None):
    """BOARDS, the list it picks from and the keys, for the length of one test."""
    saved = boards.WANTED, boards.BOARDS, boards.TOKENS
    boards.WANTED = list(keys)
    if boards_ is not None:
        boards.BOARDS = boards_
    if tokens is not None:
        boards.TOKENS = tokens
    try:
        yield
    finally:
        boards.WANTED, boards.BOARDS, boards.TOKENS = saved


def poll(source, client, b, sink=pipeline.sink):
    asyncio.run(source._poll(client, b, sink))


# --- the readers -------------------------------------------------------------

def test_boards_read_each_board_the_way_it_writes():
    cjl, = feeds.rss(CJL_RSS)
    assert cjl.id == cjl.url == "https://cryptojobslist.com/jobs/senior-backend-engineer-at-nitra"
    assert (cjl.title, cjl.company, cjl.location) == (
        "Senior Backend Engineer", "nitra", "New York, New York, USA")
    assert cjl.at == 0, "CryptoJobsList dates nothing"
    assert cjl.body.startswith("Who we are:\nNitra builds fintech for doctors & clinics."), \
        "the board's own category links go, the employer's text stays: " + cjl.body
    assert "• Node.js & Postgres" in cjl.body and "Budget <$200k" in cjl.body, \
        "list items stay items, and entities are read after the tags are gone"
    assert "\n•\n" not in cjl.body + "\n" and not cjl.body.endswith("•"), "an empty item leaves nothing"
    assert "Apply here" not in cjl.body and "Tags:" not in cjl.body
    assert "description" not in cjl.raw, "raw is for debugging, without the text twice"

    remotive, = feeds.rss(REMOTIVE_RSS)
    assert remotive.id == "https://remotive.com/remote-jobs/software-development/senior-react-2087001"
    assert (remotive.company, remotive.location, remotive.kind, remotive.tags) == (
        "Acme Labs", "Europe", "contract", ("Software Development",))
    assert remotive.at == 1794688433
    assert remotive.body == "Build our React front end."

    stub, full = feeds.rss(HASHTAG_RSS)
    assert stub.id == "hashtagweb3:JR2001288" and stub.url == "https://hashtagweb3.com/eng821"
    assert (stub.title, stub.company, stub.location) == (
        "Director, Trading Platform Engineering", "Bullish", "Hong Kong"), \
        "the fields written into the description are lifted out of it"
    assert stub.body == "", "and a description that was nothing else is none"
    assert full.title == "Deal Pricing" and full.company == "Stripe"
    assert full.body == "Deal Pricing\n\nStripe is a financial infrastructure platform.", full.body

    job, = feeds.remoteok(REMOTEOK_JSON)
    assert (job.id, job.title, job.company) == ("1137799", "Backend Engineer", "Clera")
    assert job.url.startswith("https://remoteOK.com/remote-jobs/"), "the link its terms ask for"
    assert job.salary == "$90,000–$120,000 a year" and job.tags == ("python", "backend")
    assert job.at == 1794873629
    assert job.body == "Build the API.", "the closing tag is this server's address, and goes"
    assert "RMTY" not in str(job.raw), "nor is it kept in raw"

    w3, = feeds.web3career(WEB3CAREER_JSON)
    assert (w3.id, w3.title, w3.company, w3.location) == ("131313", "Solidity Developer", "Phantom", "Remote")
    assert w3.url == "https://web3.career/solidity-developer-phantom/131313?utm_source=api", \
        "apply_url, exactly as it came"
    assert w3.body == "Write contracts." and w3.salary == "$120k - $150k"
    assert w3.at == 1795007032
    roots = feeds.web3career(
        b'[{"id": "1", "title": "Designer", "apply_url": "https://web3.career/d/1?utm_source=api",'
        b' "location": "Berlin", "remote": true},'
        b' {"id": "2", "title": "Writer", "url": "https://web3.career/w/2"}]')
    assert [(job.id, job.location) for job in roots] == [("1", "Berlin (remote)")], \
        "the documented fallback: the root is the listings"
    assert roots.dropped == 1, "its terms name apply_url, not url: a listing without it is no card"


def test_boards_turn_away_what_is_not_a_feed():
    for reader, body in ((feeds.rss, b"<html><body>Just a moment...</body></html>"),
                         (feeds.rss, b"not xml at all"),
                         (feeds.remoteok, b"<!DOCTYPE html>"),
                         (feeds.remoteok, b'{"error": "nope"}'),
                         (feeds.web3career, b'["a", "b"]')):
        try:
            reader(body)
        except feeds.BoardError as exc:
            assert exc.kind == "notfeed", exc
        else:
            raise AssertionError(f"{reader.__name__} read {body!r} as a feed")
    assert feeds.web3career(b"[]") == [], "an empty answer is no listings, not a broken one"
    nameless = REMOTIVE_RSS.replace(b"<title>Senior React Full-stack Developer</title>", b"")
    assert feeds.rss(nameless) == [], "a listing with no title is skipped, not a crash"
    assert feeds.rss(nameless).dropped == 1, "and counted"


def test_boards_read_every_date_they_write():
    assert feeds.when("Sat, 14 Nov 2026 20:33:53 GMT") == 1794688433
    assert feeds.when("2026-11-17T00:00:29+00:00") == 1794873629
    assert feeds.when("2026-11-17T00:00:29Z") == 1794873629
    assert feeds.when("2026-11-17T00:00:29") == 1794873629, "no zone is UTC"
    assert feeds.when("2026-11-18 13:03:52 +0000") == 1795007032
    assert feeds.when("1794873629") == feeds.when(1794873629) == 1794873629
    assert feeds.when(1794873629000) == 1794873629, "milliseconds, as JavaScript writes them"
    for nothing in (None, "", "yesterday", True, -5, "0"):
        assert feeds.when(nothing) == 0, nothing
    # What once took the whole source down: a date that makes int() raise.
    for garbage in ("\u00b2", "9" * 5000, float("inf"), float("nan"), 10**30, "1e999",
                    "Sat, 14 Nov 99999 20:33:53 GMT", [], {}):
        assert feeds.when(garbage) == 0, garbage


def test_boards_cut_what_the_board_wrote_and_keep_what_the_employer_did():
    # CryptoJobsList's «Apply here 👉» glued to the employer's last sentence.
    glued = ("<p>Join us.<strong>Apply here</strong> \U0001f449 "
             '<a href="https://cryptojobslist.com/jobs/x?utm_medium=RSS">Engineer</a></p>\n')
    assert feeds.describe(glued)[0] == "Join us.", feeds.describe(glued)
    markdown = ("<p>Join us.</p>**Apply here** \U0001f449 "
                "[IT Engineer](https://cryptojobslist.com/jobs/it-engineer?utm_medium=RSS)")
    assert feeds.describe(markdown)[0] == "Join us.", "and in markdown, as a fifth of them are"
    own = "<p>We pay well.</p><p>Apply here: https://acme.example/careers</p>"
    assert feeds.describe(own)[0].endswith("Apply here: https://acme.example/careers"), \
        "an employer's own «apply here» is the employer's"

    # A field line that says something the listing's own field does not stays.
    body, lifted = feeds.describe("<p>Location: Ohio residents only</p><p>Build it.</p>",
                                  {"location": "Remote"})
    assert body == "Location: Ohio residents only\n\nBuild it." and lifted == {}, body
    body, lifted = feeds.describe("<p>Location: 100% remote</p><p>Build it.</p>", {"location": ""})
    assert body == "Build it." and lifted == {"location": "100% remote"}, "one that fills a gap is lifted"
    odd = HASHTAG_RSS.replace(b"<p><strong>Position:</strong> Deal Pricing</p>",
                              b"<p><strong>Position:</strong> Full-time, remote</p>")
    assert feeds.rss(odd)[1].title == "Deal Pricing at Stripe", \
        "a description's first line never stands in for the board's own title"

    # Remote OK: double-encoded text read back, an escaped description read twice.
    assert feeds.mend("Engineer \u00e2\x80\x94 Kubernetes at Sotheby\u00e2\x80\x99s") == \
        "Engineer \u2014 Kubernetes at Sotheby\u2019s"
    assert feeds.mend("R\u00e9sum\u00e9 \u00e9\u00bb") == "R\u00e9sum\u00e9 \u00e9\u00bb", \
        "Latin-1 that is not UTF-8 read wrongly stays as it is"
    assert feeds.plain("&lt;p&gt;&lt;span&gt;Ship it&lt;/span&gt;&lt;/p&gt;") == "Ship it"
    assert feeds.plain("<p>budget &lt;$500 &amp; up</p>") == "budget <$500 & up"

    # The reader's own IP address, whatever the paragraph round it says.
    reworded = "Say SUNNY, tag RMTYwLjc5LjEwNi4yMzU= (#RMTYwLjc5LjEwNi4yMzU=). Requirements: Rust."
    assert "RMTY" not in feeds.unmark(reworded) and "Requirements: Rust." in feeds.unmark(reworded)
    job, = feeds.remoteok(REMOTEOK_JSON.replace(
        b'"position": "Backend Engineer"', b'"position": "Backend Engineer \xc3\xa2\xc2\x80\xc2\x94 API"'))
    assert job.title == "Backend Engineer \u2014 API", job.title

    # Markup a hostile feed could write to hold the event loop: linear now.
    started = time.monotonic()
    feeds.plain("<script>" * 20_000 + "<" * 100_000 + "<!--" * 20_000)
    assert time.monotonic() - started < 2, "quadratic markup"


# --- a listing as a post -------------------------------------------------------

def test_boards_hand_over_a_listing_as_a_post():
    b = board("t_post", label="Remote OK")
    now = int(time.time())
    item = listing("x1", company="  Acme   Labs ", location="Berlin", salary="$5k a month",
                   kind="contract", tags=("rust", "web3"), at=now - 120)
    post = boards.normalize(b, item, now)
    assert post.source == "boards:t_post" and post.platform == "boards"
    assert post.external_id == "x1" and post.url == "https://example.org/job/x1"
    assert post.text.split("\n\n")[0] == (
        "Rust developer x1\nCompany: Acme Labs\nLocation: Berlin\nSalary: $5k a month\n"
        "Employment: contract\nTags: rust, web3"), "the fields first: stage 1 reads 1500 characters"
    assert post.text.endswith("Build a Rust indexer for our chain.")
    assert post.author == "Acme Labs" and post.author_key == "boards:acme labs", \
        "an employer is one block across every board"
    assert post.created_at == now - 120
    assert "Remote OK" in post.about and "job board" in post.about
    assert not post.title_only

    bare = boards.normalize(b, listing("x2", body="", company="", age=None), now)
    assert bare.title_only and bare.text == "Rust developer x2\nLocation: Remote"
    assert bare.author is None and bare.author_id is None, "nobody to block"
    assert bare.created_at == now, "an undated listing is dated when it was read"
    ahead = boards.normalize(b, listing("x3", age=-3600), now)
    assert ahead.created_at == now, "a date in the future is the board's clock"


# --- polling -------------------------------------------------------------------

def test_boards_hand_over_each_listing_once():
    b = board("t_once")
    source = boards.BoardsSource()
    first = answer(listing("a", age=600), listing("old", age=boards.MAX_AGE + 600),
                   listing("undated", age=None))
    client = FakeClient(first)
    poll(source, client, b)
    assert [p.external_id for p in drain()] == ["a"], \
        "the first read: what is new enough, and nothing nobody can date"
    assert journalled("boards:t_once", "old")["reason"] == "before_added", \
        "up before the board was first read: by design, not a loss (`too_old` is one)"
    assert journalled("boards:t_once", "undated")["reason"] == "before_added"

    poll(source, client, b)
    assert drain() == [], "the same answer twice is nothing new"

    client.answers = [answer(listing("a", age=600), listing("undated", age=None),
                             listing("later", age=None), listing("b", age=30))]
    poll(source, client, b)
    assert [p.external_id for p in drain()] == ["b", "later"], \
        "after the first read, new is new, dated or not — oldest first, undated as read now"

    # The claim ledger forgets a post after a week; the board's ledger does not
    # while the listing is still up.
    store.conn().execute("DELETE FROM seen WHERE source = 'boards:t_once'")
    store.conn().commit()
    poll(source, client, b)
    assert drain() == [], "a listing up for a month is not read as new every week"
    assert boards_store.known("t_once", ["a", "b", "later", "undated", "old"]) == {
        "a", "b", "later", "undated", "old"}


def test_boards_a_new_undated_listing_after_the_first_read_arrives():
    b = board("t_undated")
    source = boards.BoardsSource()
    client = FakeClient(answer(listing("u1", age=None)))
    poll(source, client, b)
    assert drain() == []
    client.answers = [answer(listing("u1", age=None), listing("u2", age=None))]
    poll(source, client, b)
    assert [p.external_id for p in drain()] == ["u2"]


def test_boards_a_sink_that_breaks_leaves_nothing_unread():
    b = board("t_broken_sink")
    source = boards.BoardsSource()
    items = [listing(f"s{n}", age=600 - n) for n in range(3)]
    client = FakeClient(answer(*items, validators=('"v1"', "")))
    calls = {"n": 0}

    async def locked(post):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("database is locked")
        return await pipeline.sink(post)

    try:
        poll(source, client, b, locked)
    except RuntimeError:
        pass
    else:
        raise AssertionError("a sink that raises reaches the supervisor")
    assert boards_store.known("t_broken_sink", ["s0", "s1", "s2"]) == set(), "nothing counts as read"
    assert "t_broken_sink" not in source._validators, \
        "nor is the board asked next time whether anything changed"
    assert [p.external_id for p in drain()] == ["s0"]
    poll(source, client, b)
    assert [p.external_id for p in drain()] == ["s1", "s2"], \
        "the rest arrive with the next read, and the first is not sent twice"
    assert client.asked[-1][2] == ("", ""), "asked for everything, not for changes"
    poll(source, client, b)
    assert client.asked[-1][2] == ('"v1"', ""), "once handed over, its validators are kept"


def test_boards_an_unchanged_board_is_a_clean_read():
    b = board("t_304")
    source = boards.BoardsSource()
    today = store.day()
    before = store.platform_stats(today, today).get("boards", {})
    client = FakeClient(answer(listing("n1"), validators=('"e1"', "Wed, 18 Nov 2026 13:44:59 GMT")),
                        feeds.Answer(None, ('"e1"', "Wed, 18 Nov 2026 13:44:59 GMT")))
    poll(source, client, b)
    drain()
    registry.health.pop("boards", None)
    poll(source, client, b)
    assert client.asked[-1][2] == ('"e1"', "Wed, 18 Nov 2026 13:44:59 GMT")
    assert drain() == []
    assert registry.health["boards"]["last_ok"] > 0, "a 304 is a read that came back clean"
    after = store.platform_stats(today, today)["boards"]
    for kind, n in (("poll", 2), ("unchanged", 1), ("fetched", 1), ("fresh", 1)):
        assert after.get(kind, 0) - before.get(kind, 0) == n, kind


def test_boards_one_board_s_trouble_is_its_own():
    b = board("t_fail")
    source = boards.BoardsSource()
    today = store.day()
    before = store.platform_stats(today, today).get("boards", {})
    transient = feeds.BoardError("HTTP 503: down", kind="5xx", status=503)
    client = FakeClient(transient)
    client.errors["5xx"] = 3
    with alerts() as sent:
        poll(source, client, b)
        assert sent == [], "a blip is retried at the next interval, and nobody is woken"
        assert "t_fail" in source._failed
        after = store.platform_stats(today, today)["boards"]
        assert after.get("poll_fail", 0) - before.get("poll_fail", 0) == 1
        assert after.get("err:5xx", 0) - before.get("err:5xx", 0) == 3, "every attempt is counted"
        assert not client.errors

        refused = feeds.BoardFatal("HTTP 401: bad token", status=401)
        keyed = board("t_fail", token="T_FAIL_TOKEN")
        client.answers = [refused]
        poll(source, client, keyed)
        poll(source, client, keyed)
        poll(boards.BoardsSource(), client, keyed)
        assert len(sent) == 1 and "T_FAIL_TOKEN" in sent[0], \
            "a refusal is told once, with what to check — not again at every read, nor by a deploy"
        client.answers = [answer(listing("f1"))]
        poll(source, client, keyed)
        drain()
        assert "t_fail" not in source._failed
        client.answers = [feeds.BoardFatal("HTTP 404: gone", status=404)]
        poll(source, client, b)
        assert len(sent) == 2 and "BOARDS" in sent[1], "a new refusal after a clean read is told again"

        forbidden = board("t_fail_403", token="T_403_TOKEN")
        client.answers = [feeds.BoardFatal("HTTP 403: forbidden", status=403)]
        poll(source, client, forbidden)
        assert len(sent) == 3 and "T_403_TOKEN" in sent[2], "a 403 to a keyed read: the key too"
        sent.pop()

        moved = feeds.BoardFatal("HTTP 302: sent to /web3-jobs-api", kind="redirect", status=302)
        keyed_too = board("t_fail_key", token="T_KEY_TOKEN")
        client.answers = [moved]
        poll(source, client, keyed_too)
        assert len(sent) == 3 and "T_KEY_TOKEN" in sent[2], \
            "web3.career sends a key it refuses to the page that sells one: check the key"


def test_boards_read_a_keyed_board_with_its_key():
    keyed = board("t_keyed", token="T_KEYED")
    client = FakeClient(answer(listing("k1")))
    with reading("t_keyed", boards_=(keyed,), tokens={"t_keyed": "the-key"}):
        poll(boards.BoardsSource(), client, keyed)
    drain()
    assert client.asked[-1][1] == "the-key"


def test_boards_tell_of_a_board_that_stays_down():
    b = board("t_down")
    source = boards.BoardsSource()
    client = FakeClient(feeds.BoardError("HTTP 503: down", kind="5xx", status=503))
    with alerts() as sent:
        poll(source, client, b)
        assert sent == [], "a blip mends by itself"
        store.conn().execute("UPDATE board_state SET failing_since = failing_since - ?"
                             " WHERE board = 't_down'", (boards.FAIL_ALERT,))
        poll(source, client, b)
        poll(boards.BoardsSource(), client, b)
        assert len(sent) == 1 and "Board t_down не читается" in sent[0] and "503" in sent[0], sent
        client.answers = [answer(listing("d1"))]
        poll(source, client, b)
        drain()
        assert boards_store.failing("t_down", 10**9) == 10**9, "a clean read ends the run of failures"


def test_boards_a_bug_in_one_board_is_that_board_s():
    b = board("t_bug")
    source = boards.BoardsSource()
    today = store.day()
    before = store.platform_stats(today, today).get("boards", {})
    client = FakeClient(KeyError("guid"))
    poll(source, client, b)  # does not raise into the loop that reads every board
    assert "KeyError" in source._failed["t_bug"]
    after = store.platform_stats(today, today)["boards"]
    assert after.get("err:error", 0) - before.get("err:error", 0) == 1

    # An answer not one entry of which reads as a listing: the board changed
    # its format, which is a failed read, not a board with nothing new.
    unreadable = feeds.Answer([], ('"e"', ""), dropped=40)
    client.answers = [unreadable]
    poll(source, client, b)
    assert "none of the 40 entries" in source._failed["t_bug"]
    assert "t_bug" not in source._validators, "nor is it asked next time whether that changed"
    some = feeds.Answer([listing("g1")], ("", ""), dropped=2)
    client.answers = [some]
    poll(source, client, b)
    drain()
    after = store.platform_stats(today, today)["boards"]
    assert after.get("unreadable", 0) - before.get("unreadable", 0) == 2, \
        "entries that read as no listing are lost with no post to journal: counted"


def test_boards_say_so_once_when_a_board_goes_quiet():
    b = board("t_quiet", quiet=86400)
    source = boards.BoardsSource()
    client = FakeClient(answer(listing("q1")))
    with alerts() as sent:
        poll(source, client, b)
        drain()
        assert sent == []
        # Two days on, the same listings.
        store.conn().execute("UPDATE board_state SET last_new = last_new - 2 * 86400"
                             " WHERE board = 't_quiet'")
        poll(source, client, b)
        # A restart, as every deploy is: told once all the same.
        poll(boards.BoardsSource(), client, b)
        assert len(sent) == 1 and "Board t_quiet" in sent[0] and "2 дн." in sent[0], sent
        assert "<code>t_quiet</code>" in sent[0], "and which word to drop from BOARDS"
        client.answers = [answer(listing("q1"), listing("q2"))]
        poll(source, client, b)
        drain()
        store.conn().execute("UPDATE board_state SET last_new = last_new - 3 * 86400"
                             " WHERE board = 't_quiet'")
        poll(source, client, b)
        assert len(sent) == 2, "a new spell after a new listing is told again"

    # A feed that stopped answers 304 for ever: that is a quiet board too.
    stuck = board("t_quiet_304", quiet=86400)
    client = FakeClient(answer(listing("s1"), validators=('"e"', "")),
                        feeds.Answer(None, ('"e"', "")))
    with alerts() as sent:
        poll(source, client, stuck)
        drain()
        store.conn().execute("UPDATE board_state SET last_new = last_new - 2 * 86400"
                             " WHERE board = 't_quiet_304'")
        poll(source, client, stuck)
        assert len(sent) == 1 and "2 дн." in sent[0], sent

    # And so is one that fails every read, with what it fails with.
    down = board("t_quiet_down", quiet=86400)
    client = FakeClient(answer(listing("d1")), feeds.BoardError("HTTP 503: down", kind="5xx"))
    with alerts() as sent:
        poll(source, client, down)
        drain()
        store.conn().execute("UPDATE board_state SET last_new = last_new - 2 * 86400"
                             " WHERE board = 't_quiet_down'")
        poll(source, client, down)
        assert any("2 дн." in text and "Последняя ошибка: HTTP 503" in text for text in sent), sent

    # An alert that could not be sent is tried again with the next read.
    lost = board("t_quiet_unsent", quiet=86400)
    client = FakeClient(answer(listing("u1")))

    async def refuse(text):
        return False  # Telegram is down: no admin got it

    poll(source, client, lost)
    drain()
    store.conn().execute("UPDATE board_state SET last_new = last_new - 2 * 86400"
                         " WHERE board = 't_quiet_unsent'")
    with patched(notify, "alert", refuse):
        poll(source, client, lost)
    with alerts() as sent:
        poll(source, client, lost)
        assert len(sent) == 1, "not lost because Telegram was down the first time"


def test_boards_forget_a_listing_a_month_after_it_went():
    boards_store.remember("t_forget", ["gone"], 1000)
    boards_store.remember("t_forget", ["up"], 1000)
    boards_store.remember("t_forget", ["up"], 5000)
    assert boards_store.forget(2000) >= 1
    assert boards_store.known("t_forget", ["gone", "up"]) == {"up"}, \
        "renewed by every read it is in, forgotten only once the board stops showing it"


def test_boards_draw_the_line_at_max_age_exactly():
    t = 1_800_000_000
    b = board("t_edge")
    source = boards.BoardsSource()
    boards_store.begin("t_edge", t - 86400)
    boards_store.remember("t_edge", ["seen"], t - 86400)
    client = FakeClient(answer(listing("seen", at=t - 86400),
                               listing("edge", at=t - boards.MAX_AGE),
                               listing("past", at=t - boards.MAX_AGE - 1),
                               listing("half", at=t - boards.MAX_AGE // 2 - 1)))
    with patched(boards, "time", types.SimpleNamespace(time=lambda: t)), alerts():
        poll(source, client, b)
    assert sorted(p.external_id for p in drain()) == ["edge", "half"], \
        "BOARDS_MAX_AGE old is still new; a second more is not"


def test_boards_ledger_is_each_board_s_own():
    boards_store.remember("t_ledger_a", ["42"], 1000)
    assert boards_store.known("t_ledger_b", ["42"]) == set(), \
        "Remote OK and web3.career both number their listings: one id, two listings"
    many = [str(n) for n in range(1200)]
    boards_store.remember("t_ledger_a", many, 1000)
    assert boards_store.known("t_ledger_a", many) == set(many), "past SQLite's limit on parameters"

    # A read forgets what no board has shown for a month, and only that.
    now = int(time.time())
    boards_store.remember("t_ledger_old", ["gone"], now - boards_store.FORGET_AFTER - 60)
    boards_store.remember("t_ledger_other", ["recent"], now - 86400)
    poll(boards.BoardsSource(), FakeClient(answer(listing("r1"))), board("t_ledger_c"))
    drain()
    assert boards_store.known("t_ledger_old", ["gone"]) == set()
    assert boards_store.known("t_ledger_other", ["recent"]) == {"recent"}, \
        "another board's listings shown yesterday are not forgotten"


def test_boards_count_what_they_read():
    b = board("t_count")
    source = boards.BoardsSource()
    today = store.day()
    before = store.platform_stats(today, today).get("boards", {})
    client = FakeClient(answer(listing("c1", age=60), listing("c1", age=60), listing("c2", age=30)))
    poll(source, client, b)
    drain()
    client.answers = [answer(listing("c1", age=60), listing("c2", age=30), listing("c3", age=10))]
    store.conn().execute("DELETE FROM board_seen WHERE board = 't_count' AND item = 'c2'")
    store.conn().commit()
    poll(source, client, b)
    drain()
    after = store.platform_stats(today, today)["boards"]
    for kind, n in (("fetched", 2 + 3), ("fresh", 2 + 1)):
        assert after.get(kind, 0) - before.get(kind, 0) == n, \
            f"{kind}: a listing twice in one answer is one, and one the claim ledger drops is not new"


def test_boards_tell_what_they_lose():
    b = board("t_lost")
    source = boards.BoardsSource()
    today = store.day()
    before = store.platform_stats(today, today).get("boards", {})
    client = FakeClient(answer(listing("l1", age=600), listing("l2", age=300)))
    with alerts() as sent:
        poll(source, client, b)
        drain()
        # The board was first read ten days ago, and last read cleanly four
        # days ago: the bot was down since.
        store.conn().execute("UPDATE board_state SET added = added - 10 * 86400,"
                             " last_ok = ? WHERE board = 't_lost'",
                             (int(time.time()) - boards.MAX_AGE - 2 * 3600,))
        client.answers = [answer(listing("l1", age=600), listing("l2", age=300),
                                 listing("late", age=boards.MAX_AGE + 3600),
                                 listing("backdated", age=boards.MAX_AGE + 3 * 3600),
                                 listing("ancient", age=30 * 86400), listing("l3", age=60))]
        poll(source, client, b)
        assert [p.external_id for p in drain()] == ["l3"]
        assert journalled("boards:t_lost", "late")["reason"] == "too_old", \
            "up while the board could not be read, and too old once it could: a loss"
        assert journalled("boards:t_lost", "backdated")["reason"] == "listed_late", \
            "dated before a clean read that did not show it: listed late, not missed"
        assert journalled("boards:t_lost", "ancient")["reason"] == "before_added", \
            "up before the board was first read: moved up when a newer one went, not lost"
        assert len(sent) == 1 and "https://example.org/job/late" in sent[0] \
            and "backdated" not in sent[0] and "ancient" not in sent[0], sent
        sent.clear()

        # The whole answer new: everything that went up and scrolled off
        # between two reads is gone, and nobody can say what it was.
        client.answers = [answer(listing("n1", age=120), listing("n2", age=60))]
        poll(source, client, b)
        assert [p.external_id for p in drain()] == ["n1", "n2"], "what is there is read all the same"
        assert len(sent) == 1 and "сменилась целиком" in sent[0], sent
        after = store.platform_stats(today, today)["boards"]
        for kind, n in (("lost", 1), ("gap", 1), ("old", 2), ("fetched", 2 + 6 + 2)):
            assert after.get(kind, 0) - before.get(kind, 0) == n, kind

    empty = board("t_empty_first")
    client = FakeClient(answer())
    with alerts() as sent:
        poll(source, client, empty)
        client.answers = [answer(listing("e1"))]
        poll(source, client, empty)
        drain()
        assert sent == [], "a board that showed nothing before has nothing to overlap"


def test_boards_keep_an_alert_until_it_arrives():
    """An alert that reached no admin — Telegram down — is owed, not told:
    a refused key is said again with the next failed read, a quiet board with
    the next read, and the listings lost with the next read of any board."""

    async def down(text):
        return False

    source = boards.BoardsSource()
    refused = board("t_owed_key")
    client = FakeClient(feeds.BoardFatal("HTTP 403: forbidden", status=403))
    with patched(notify, "alert", down):
        poll(source, client, refused)
    with alerts() as sent:
        poll(source, client, refused)
        assert len(sent) == 1 and "Board t_owed_key не отдаёт вакансии" in sent[0], sent
        poll(source, client, refused)
        assert len(sent) == 1, "once it arrived, once"

    quiet = board("t_owed_quiet", quiet=86400)
    client = FakeClient(answer(listing("oq1")))
    with alerts():
        poll(source, client, quiet)
    drain()
    store.conn().execute("UPDATE board_state SET last_new = last_new - 2 * 86400"
                         " WHERE board = 't_owed_quiet'")
    with patched(notify, "alert", down):
        poll(source, client, quiet)
    with alerts() as sent:
        poll(source, client, quiet)
        assert len(sent) == 1 and "Board t_owed_quiet: 2 дн." in sent[0], sent

    lost, other = board("t_owed_lost"), board("t_owed_other")
    client = FakeClient(answer(listing("ol1", age=300)))
    with alerts():
        poll(source, client, lost)
        poll(source, client, other)
    drain()
    store.conn().execute("UPDATE board_state SET added = added - 10 * 86400, last_ok = ?"
                         " WHERE board = 't_owed_lost'",
                         (int(time.time()) - boards.MAX_AGE - 2 * 3600,))
    client.answers = [answer(listing("ol1", age=300),
                             listing("ol_late", age=boards.MAX_AGE + 3600))]
    # No wait before the next try: notify.AGAIN's pace is test_bot's to check.
    with patched(notify, "alert", down), patched(notify, "AGAIN", (0,)):
        poll(source, client, lost)
    client.answers = [answer(listing("ol1", age=300))]
    with alerts() as sent:
        poll(source, client, other)
        assert len(sent) == 1 and "https://example.org/job/ol_late" in sent[0], \
            ("the next read, of whichever board, sends what is owed", sent)
        poll(source, client, other)
        assert len(sent) == 1, "and only once"
    drain()


def test_boards_keep_to_their_pace_across_a_restart():
    b = board("t_pace", every=6 * 3600)
    source = boards.BoardsSource()
    poll(source, FakeClient(answer(listing("p1"))), b)
    drain()
    due = source._due(b) - time.time()
    assert 6 * 3600 - 60 < due <= 6 * 3600, due
    later = boards.BoardsSource()
    assert later._due(b) - time.time() > 6 * 3600 - 60, \
        "a deploy does not read Remotive a fifth time in a day"

    slow = feeds.BoardError("HTTP 429: slow down", kind="429", status=429)
    slow.retry_after = 3 * 86400
    poll(source, FakeClient(slow), b)
    assert source._due(b) - time.time() > 86400 - 60, "a long Retry-After is honoured, up to a day"
    assert source._due(b) - time.time() <= boards.HOLD_MAX

    store.conn().execute("UPDATE board_state SET last_read = ? WHERE board = 't_pace'",
                         (int(time.time()) + 30 * 86400,))
    assert boards.BoardsSource()._due(b) - time.time() <= 6 * 3600 + 1, \
        "a last read in the future is a clock that was ahead, not a month to wait"


def test_boards_read_each_board_on_its_own_time():
    """One board stuck in its retries holds up no other."""
    fast, stuck = board("t_fast"), board("t_stuck")
    read: list[str] = []

    class Stalling(FakeClient):
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return None

        async def read(self, b, *, token="", validators=("", "")):
            read.append(b.key)
            if b.key == "t_stuck":
                await asyncio.Event().wait()
            return answer()

    async def main():
        source = boards.BoardsSource()
        with reading("t_fast", "t_stuck", boards_=(fast, stuck), tokens={}), \
                patched(boards, "Client", lambda: Stalling()), \
                patched(boards, "INTERVAL", 0.05):
            try:
                await asyncio.wait_for(source.run(pipeline.sink), 0.5)
            except TimeoutError:
                pass

    asyncio.run(main())
    assert read.count("t_stuck") == 1 and read.count("t_fast") >= 1, read

    read.clear()
    paid = board("t_paid", token="T_PAID")

    async def without_key():
        with reading("t_fast", "t_paid", boards_=(fast, paid), tokens={}), \
                patched(boards, "Client", lambda: Stalling()), \
                patched(boards, "INTERVAL", 0.05):
            try:
                await asyncio.wait_for(boards.BoardsSource().run(pipeline.sink), 0.2)
            except TimeoutError:
                pass

    asyncio.run(without_key())
    assert "t_fast" in read and "t_paid" not in read, "a board without its key is not asked"

    class Answering(Stalling):
        async def read(self, b, *, token="", validators=("", "")):
            return answer(listing(f"{b.key}-1"))

    async def broken(post):
        raise RuntimeError("database is locked")

    async def crash():
        with reading("t_crash", boards_=(board("t_crash"),), tokens={}), \
                patched(boards, "Client", lambda: Answering()):
            await boards.BoardsSource().run(broken)

    try:
        asyncio.run(crash())
    except RuntimeError as exc:
        assert "database is locked" in str(exc), "the supervisor is shown what broke"
    else:
        raise AssertionError("a sink that raises reaches the supervisor")


# --- the client ------------------------------------------------------------------

class ScriptedClient(feeds.Client):
    """feeds.Client with its HTTP replaced by a script of (status, body) answers."""

    def __init__(self, *script, retries=2):
        super().__init__(retries=retries)
        self.script = list(script)
        self.sent: list[tuple[dict, dict]] = []

    async def _attempt(self, board, params, headers, token):
        self.sent.append((params, headers))
        status, body = self.script.pop(0)
        self.raise_for_status(status, {"Retry-After": "0"}, body, token)
        return status, body, ('"etag-2"', "")


def test_boards_client_retries_a_blip_and_not_a_refusal():
    b = board("t_client", url="https://example.org/feed", form="remoteok")
    with patched(feeds, "RETRY_BASE", 0.0):
        client = ScriptedClient((503, b"busy"), (200, REMOTEOK_JSON))
        got = asyncio.run(client.read(b, validators=('"etag-1"', "")))
        assert [job.id for job in got.listings] == ["1137799"] and got.validators == ('"etag-2"', "")
        assert client.errors == Counter({"5xx": 1})
        assert client.sent[0][1] == {"If-None-Match": '"etag-1"'}, "asked whether it changed"

        unchanged = asyncio.run(ScriptedClient((304, b"")).read(b, validators=('"etag-1"', "")))
        assert unchanged.listings is None and unchanged.validators == ('"etag-1"', "")

        keyed = board("t_client", url="https://example.org/api", form="web3career", token="T")
        refusing = ScriptedClient((401, b"invalid token sekrit-key"), (200, WEB3CAREER_JSON))
        try:
            asyncio.run(refusing.read(keyed, token="sekrit-key"))
        except feeds.BoardFatal as exc:
            assert "sekrit-key" not in str(exc), "the key never reaches a message"
        else:
            raise AssertionError("a refused key is not a blip")
        assert len(refusing.sent) == 1, "and is not asked again at once"
        assert refusing.sent[0][0] == {"limit": "100", "token": "sekrit-key"}

        broken = ScriptedClient((200, b"<html>"), (200, b"<html>"), (200, b"<html>"))
        try:
            asyncio.run(broken.read(b))
        except feeds.BoardError as exc:
            assert exc.kind == "notfeed" and not isinstance(exc, feeds.BoardFatal)
        else:
            raise AssertionError("a page that is not the feed is not an empty feed")
        assert broken.errors == Counter({"notfeed": 3})
    assert feeds.scrub("url='https://x/api?token=abc'", "abc") == "url='https://x/api?token=***'"
    scrubbed = feeds.scrub("https://x/api?limit=1&token=ab%2Bc/d%3D: ab+c/d=", "ab+c/d=")
    assert scrubbed.startswith("https://x/api?limit=1&token=***") and "ab" not in scrubbed, \
        "however the key was encoded on the way: " + scrubbed


class FakeResponse:
    def __init__(self, status, body=b"", headers=None):
        self.status, self.headers = status, headers or {}
        self.content = self
        self._body = body

    async def iter_chunked(self, size):
        for start in range(0, len(self._body), size):
            yield self._body[start:start + size]

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None


class FakeSession:
    """aiohttp's session, answering from a script and keeping what it was asked."""

    def __init__(self, *responses):
        self.responses, self.asked = list(responses), []

    def get(self, url, **kwargs):
        self.asked.append((url, kwargs))
        return self.responses.pop(0)


def test_boards_client_backs_off_as_asked():
    b = board("t_backoff", url="https://example.org/feed", form="remoteok")
    waits: list[float] = []

    async def sleep(seconds):
        waits.append(seconds)

    class Waiting(ScriptedClient):
        def __init__(self, *script, after=None, retries=2):
            super().__init__(*script, retries=retries)
            self.after = after

        async def _attempt(self, board, params, headers, token):
            status, body = self.script.pop(0)
            self.raise_for_status(status, {"Retry-After": self.after} if self.after else {},
                                  body, token)
            return status, body, ("", "")

    with patched(feeds.asyncio, "sleep", sleep):
        asyncio.run(Waiting((429, b""), (200, REMOTEOK_JSON), after="30").read(b))
        assert waits == [30.0], "Retry-After as the board said it"
        waits.clear()
        try:
            asyncio.run(Waiting((503, b""), (503, b""), (503, b"")).read(b))
        except feeds.BoardError as exc:
            assert exc.kind == "5xx" and not isinstance(exc, feeds.BoardFatal)
        assert len(waits) == 2 and 8 <= waits[0] <= 12 and 16 <= waits[1] <= 24, \
            f"ten seconds, then twice that, a little spread: {waits}"
        waits.clear()
        try:
            asyncio.run(Waiting((429, b""), (200, REMOTEOK_JSON), after="3600").read(b))
        except feeds.BoardError as exc:
            assert exc.retry_after == 3600.0, "left to the adapter, which waits it out"
        else:
            raise AssertionError("an hour is not slept through in a retry")
        assert waits == []
        asyncio.run(Waiting((429, b""), (200, REMOTEOK_JSON), after="-5").read(b))
        assert waits and waits[0] >= 0, "a negative header is no spin"


def test_boards_client_reads_one_request_as_asked():
    keyed = board("t_http", url="https://example.org/api", form="web3career", token="T")
    client = feeds.Client(retries=0)
    client._session = FakeSession(FakeResponse(
        302, b"", {"Location": "https://web3.career/web3-jobs-api?token=sekrit"}))
    try:
        asyncio.run(client.read(keyed, token="sekrit"))
    except feeds.BoardFatal as exc:
        assert exc.kind == "redirect" and exc.status == 302 and "sekrit" not in str(exc), exc
    else:
        raise AssertionError("a refused key sent elsewhere is a refusal")
    assert client._session.asked[0][1]["allow_redirects"] is False, \
        "a board read with a key is not followed to the page that sells one"

    class Exploding(FakeSession):
        def get(self, url, **kwargs):
            raise aiohttp.TooManyRedirects(
                types.SimpleNamespace(real_url="https://example.org/api?limit=100&token=se%2Fkrit"),
                (), message="too many redirects for https://example.org/api?token=se/krit")

    client._session = Exploding()
    try:
        asyncio.run(client.read(keyed, token="se/krit"))
    except feeds.BoardError as exc:
        assert exc.kind == "net" and "krit" not in str(exc), exc
    else:
        raise AssertionError("aiohttp's error is a failed read")

    plain_board = board("t_http", url="https://example.org/feed.rss")
    client._session = FakeSession(FakeResponse(
        200, REMOTIVE_RSS, {"ETag": '"x"', "Last-Modified": "Wed, 18 Nov 2026 14:32:48 GMT"}))
    got = asyncio.run(client.read(plain_board, validators=('"w"', "Tue, 17 Nov 2026 10:00:00 GMT")))
    assert len(got.listings) == 1 and got.validators == ('"x"', "Wed, 18 Nov 2026 14:32:48 GMT")
    asked = client._session.asked[0][1]
    assert asked["allow_redirects"] is True, "a feed that moved is followed"
    assert asked["headers"] == {"If-None-Match": '"w"',
                                "If-Modified-Since": "Tue, 17 Nov 2026 10:00:00 GMT"}

    client._session = FakeSession(FakeResponse(403, b"<html>Just a moment...</html>",
                                               {"cf-mitigated": "challenge"}))
    try:
        asyncio.run(client.read(plain_board))
    except feeds.BoardError as exc:
        assert exc.kind == "antibot" and not isinstance(exc, feeds.BoardFatal), exc
    else:
        raise AssertionError("a browser check is no feed")

    with patched(feeds, "MAX_BYTES", 1000):
        client._session = FakeSession(FakeResponse(200, b"x" * 5000))
        try:
            asyncio.run(client.read(plain_board))
        except feeds.BoardError as exc:
            assert exc.kind == "notfeed" and "not read" in str(exc), exc
        else:
            raise AssertionError("an answer past the cap is not read into memory")


# --- configuration -----------------------------------------------------------------

def test_boards_refuse_a_configuration_they_cannot_read():
    source = boards.BoardsSource()
    with reading("remoteok", "hashtagweb3", "cryptojobslist", "remotive", tokens={}):
        source.validate()  # the shipped list, without the board that takes a key

    def refused(**patch) -> bool:
        saved = {name: getattr(boards, name) for name in patch}
        for name, value in patch.items():
            setattr(boards, name, value)
        try:
            source.validate()
        except SystemExit:
            return True
        finally:
            for name, value in saved.items():
                setattr(boards, name, value)
        return False

    assert refused(WANTED=["remoteok", "remotiv"]), "a typo in BOARDS is not read as nothing"
    assert refused(WANTED=[]), "nothing to read is not a way to run"
    assert refused(WANTED=["web3career"], TOKENS={}), "only a board that takes a key, without it"
    assert not refused(WANTED=["remoteok", "web3career"], TOKENS={}), \
        "a key missing skips its board, and is no reason for the bot not to start"
    assert not refused(WANTED=["web3career"], TOKENS={"web3career": "k"})
    assert refused(WANTED=["remotive"], MAX_AGE=6 * 3600), \
        "a listing could age out between two of Remotive's reads"
    assert refused(WANTED=["remotive"], MAX_AGE=26 * 3600), \
        "Remotive shows a listing a day after it went up, dated then: a day and six hours old"
    assert not refused(WANTED=["remotive"], MAX_AGE=31 * 3600)
    assert not refused(WANTED=["remoteok"], MAX_AGE=26 * 3600), "a board with no lag needs no day"
    assert refused(WANTED=["remoteok"], INTERVAL=0)
    odd = board("odd", form="atom")
    assert refused(WANTED=["odd"], BOARDS=(odd,)), "a form with no reader"
    twice = (*board_list.BOARDS, board("remoteok"))
    assert refused(WANTED=["remoteok"], BOARDS=twice), "two boards under one feed name"
    upper = board("Remote")
    assert refused(WANTED=["remote"], BOARDS=(upper,)), "a key BOARDS could not spell"


def test_boards_adapter_names_no_board():
    """What makes "a new board is one entry" true: the adapter reads BOARDS and
    never spells a key of its own."""
    text = (pathlib.Path(boards.__file__).parent / "adapter.py").read_text(encoding="utf-8")
    for b in board_list.BOARDS:
        assert not re.search(rf"[\"']{b.key}[\"']", text), f"adapter.py names {b.key!r}"
    saved = boards.WANTED, boards.TOKENS
    env = {name: os.environ.pop(name, None) for name in ("BOARDS", "WEB3CAREER_TOKEN")}
    try:
        fresh = importlib.reload(boards)
        assert fresh.WANTED == [b.key for b in board_list.BOARDS], "unset, BOARDS is every board"
        assert [b.key for b in fresh.readable()] == [b.key for b in board_list.BOARDS if not b.token], \
            "read, those that need no key"
        os.environ["WEB3CAREER_TOKEN"] = "k"
        fresh = importlib.reload(boards)
        assert "web3career" in [b.key for b in fresh.readable()], "and one that takes a key, once it has it"
    finally:
        os.environ.pop("WEB3CAREER_TOKEN", None)
        for name, value in env.items():
            if value is not None:
                os.environ[name] = value
        importlib.reload(boards)
        boards.WANTED, boards.TOKENS = saved


def test_boards_report_on_themselves():
    source = boards.BoardsSource()
    with reading("remoteok", "remotive", tokens={}):
        titles = source.titles()
        assert titles["boards:remoteok"] == "Remote OK" and titles["boards:remotive"] == "Remotive", \
            "a board is named as it names itself: the credit its terms ask for"
        assert titles["boards:hashtagweb3"] == "Hashtag Web3", \
            "a board dropped from BOARDS keeps its name on the cards it already sent"
        lines = source.describe()
        assert "<code>boards:remoteok</code>" in lines[0] and 'href="https://remoteok.com"' in lines[0]
        assert "раз в 6ч" in lines[1], "Remotive is read four times a day, as it asks"
        assert "BOARDS" in source.legend()[0] and "раз в 15м" in source.legend()[0]
        with reading("remoteok", "web3career", tokens={}):
            assert "⚠️ не читается: нет ключа в WEB3CAREER_TOKEN" in source.describe()[1]
            assert "web3career ⚠️ нет ключа WEB3CAREER_TOKEN" in source.vitals()[-2]
        *warnings, marks, today = source.vitals()
        assert marks.startswith("доски: remoteok"), marks
        assert today.startswith("сегодня: опросов")
        source._failed["remotive"] = "HTTP 503 <b>"
        assert "remotive ⚠️ не читается" in source.vitals()[-2]
        assert "⚠️ HTTP 503 &lt;b&gt;" in source.describe()[1], "an error is shown, escaped"

    with reading("t_seen_a", "t_seen_b", "t_seen_a",
                 boards_=(board("t_seen_a", quiet=86400), board("t_seen_b")), tokens={}):
        assert [b.key for b in boards.selected()] == ["t_seen_a", "t_seen_b"], "BOARDS twice is once"
        now = int(time.time())
        boards_store.begin("t_seen_a", now - 3 * 86400)
        boards_store.renew("t_seen_a", now - 2 * 86400)
        boards_store.begin("t_seen_b", now - 3600)
        lines = source.describe()
        assert "новая вакансия 2д назад" in lines[0] and "⚠️ давно ничего нового" in lines[0], lines
        assert "новых ещё не было" in lines[1] and "⚠️" not in lines[1], lines
        today = store.day()
        store.bump_platform("boards", "poll_fail")
        store.bump_platform("boards", "err:5xx")
        store.bump_platform("boards", "lost")
        warnings = source.vitals()[:-2]
        assert any(w.startswith("⚠️ неудачных опросов") and "5xx×" in w for w in warnings), warnings
        assert any("потерянных вакансий" in w for w in warnings), warnings

        built = registry.load(["boards"])
        assert [s.name for s in built] == ["boards"] and isinstance(built[0], boards.BoardsSource)
        assert registry.owner(built, "https://remoteok.com/api") is None, \
            "the boards are configuration: /add never reaches this source"

    with patched(bot, "source_titles", lambda: {"boards:remoteok": "Remote OK"}):
        assert bot._where({"source": "boards:remoteok"}) == "📋 Доски вакансий · Remote OK", \
            "the card names the board, which is the credit"
    text = bot._plain(bot.render_platform_stats(
        "boards", "Доски вакансий за сегодня",
        {"boards:remoteok": {"seen": 12, "passed": 3, "orders": 2}},
        {"poll": 96, "unchanged": 40, "quiet": 1, "err:notfeed": 1},
        {"boards:remoteok": "Remote OK"}, {},
    ))
    assert "Доска" in text and "Remote OK" in text, text
    assert "лента не менялась · 40" in text and "доска затихла · 1" in text
    assert "ошибка: не лента · 1" in text
    assert "boards" in bot.help_text(admin=True), "the menus name the platform"
