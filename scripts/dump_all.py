"""Dump what the bot reads, with what it did with each message, for testing
the prompts against real traffic.

Run on the VPS, from the checkout the service runs out of, with its .env:

    set -a && . ./.env && set +a
    sudo systemctl stop tgparser          # or TG_DUMP_SESSION, see below
    uv run python scripts/dump_all.py --days 7
    sudo systemctl start tgparser

It writes dump-<stamp>/ and dump-<stamp>.tar.gz beside it; the archive is the
one file to copy off the box.

  telegram.jsonl  every message with text from every chat in `sources`, oldest
                  first per chat, in the row shape `scripts/replay.py run` reads
                  — plus `prod`, what production did with it (below)
  hn.jsonl        --hn: every top-level comment of the threads HN_THREADS reads,
                  posted in the last --days, off Algolia — plus `prod`. With
                  the bot up: where it is in a thread is in memory, so "not
                  read yet" is told by the clock, and it refuses otherwise
  mail.jsonl      --mail: every letter of a watched forum or LinkedIn in the
                  last --days, over IMAP with EXAMINE and BODY.PEEK, each post
                  it makes plus `prod`; a letter with none is its verdict alone
  reddit.jsonl    --reddit: every post of the last --days in every subreddit
                  the bot reads — plus `prod`. Read in groups small enough for
                  each listing to reach the whole week under Reddit's floor (a
                  group that hits it is split), a page every 75s: hours for two
                  hundred subreddits, and resumable with the same -o. Not from
                  the VPS: the bot spends the host's whole anonymous budget, and
                  a dump beside it gets both of them 429s. Run it from another
                  machine on a copy of the database (--db), --no-telegram. The
                  copy with `sqlite3 tgparser.db ".backup copy.db"`, never `cp`:
                  a live WAL database copied by hand can be torn
  journal.jsonl   the `journal` table, every source: each post's text, what
                  each stage made of it, which model said so, under which
                  prompt — the rejected ones included — and for an order
                  where its card went
  orders.jsonl    the `orders` table: what got through, its text and payload,
                  and `card`, how many topics and DMs it reached
  pending.jsonl   the queue as it stands: stage, tries, strikes, when next
  blocked.jsonl   the authors «Блок» stopped reading
  prompts.json    the system prompts this checkout sends now, with the version
                  the journal names each by, and every version kept so far
  stats.jsonl     the daily counters, the funnel stage by stage
  manifest.json   per chat and per source: read, verdicts, errors; the commit,
                  the settings (no secret's value) and the prompt versions

`prod` is read out of the production database, which is opened read-only:

  order     it became an order, or was folded into one (`order_id`, `tier`);
            `outcome` is `hidden` for one an older version stored without a
            card
  queued    still in `pending`, waiting for a verdict
  rejected  read, and dropped by stage 1 or stage 2, or its author was blocked
            — `outcome` says which when the journal has it (`blocked` for a
            block); these are the ones to check for lost orders
  skipped   turned away by the reader before the models, by design: `reason`
            says why (no text, a subreddit added after it, a letter's subject)
  lost      the bot had it and never judged it: given up after a week in the
            queue, a queue row that would not load, a journal row left at
            queued with nothing queued, or a post the reader came to too late
            to read (`too_old`). As bad as missed
  dup       mail only: a topic or a role the mailbox ledger had already
  unread    posted after the bot last read the feed — above a chat's cursor,
            a letter past the mailbox's, a post since the last complete
            Reddit poll or the last HN poll — e.g. while it was stopped
  missed    none of the above, and new enough to know — the reader lost it
  null      too old to tell: claims are kept a week, and nothing posted before
            the chat, the subreddit, the forum or LinkedIn reading was added
            was ever read

When the journal has the post, `outcome` and `reason` carry its exact
verdict too — `stage1`, `not_order`, `rejected` with the reason, and so on.

The session. The bot's own TG_SESSION used from a second process while the bot
is connected can get the key revoked by Telegram (AUTH_KEY_DUPLICATED), and the
bot is logged out until a new session is minted. So on TG_SESSION the script
will not start while the service is active. Stop it for the few minutes the
dump takes: when it is back it reads every chat from its cursor, so nothing
posted meanwhile is lost. Or mint a second session with scripts/login.py and
pass it as TG_DUMP_SESSION for this command only, and the bot can stay up. A
bot run some other way than the systemd unit is not detected — stop it by hand.

The output is chat messages with people's usernames in them: files are written
readable by their owner only, and `dump-*` is in .gitignore.

On the VPS, with TG_DUMP_SESSION, in one go; on TG_SESSION, Telegram with the
bot stopped and the rest once it is back:

    uv run python scripts/dump_all.py --days 7 --hn --mail
    uv run python scripts/dump_all.py --days 7 -o dump-tg              # stopped
    uv run python scripts/dump_all.py --days 7 --no-telegram --hn --mail  # back up

Anywhere else, on a copy:

    uv run python scripts/dump_all.py --db copy.db --no-telegram --reddit
"""

import argparse
import asyncio
import dataclasses
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from telethon import TelegramClient  # noqa: E402
from telethon.errors import FloodWaitError  # noqa: E402
from telethon.sessions import StringSession  # noqa: E402

from src.tgparser.core import store  # noqa: E402
from src.tgparser.core.models import Post  # noqa: E402
from src.tgparser.sources.telegram import adapter as tg  # noqa: E402

# A claim older than this may already be pruned, so a message this old that is
# not in `seen` says nothing. Two sweeps short of CLAIM_KEEP, since the sweep
# runs hourly and the claim is written a poll after the message.
HORIZON = store.CLAIM_KEEP - 2 * store.PRUNE_INTERVAL
# The funnel as /stats reads it, in pipeline order.
FUNNEL = ("seen", "cheap", "passed", "smart", "orders", "maybe", "vacancies", "pitched",
          "dupes", "blocked", "dropped", "unparsed", "failed")
# A flood wait longer than Telethon sleeps through on its own (120 s) is slept
# once more, up to this, and the chat read again; beyond it the chat is skipped.
FLOOD_RETRY_MAX = 900
# Journal outcomes of a post the bot had and never judged: given up after a
# week, a queue row that would not load, or a row left at queued or passed with
# nothing in the queue (its verdict never written). And the reader's skips that
# are a loss rather than a choice: a post written since the last read and too
# old by the time it was read — journal_skip never writes over a claim, so the
# row alone says nobody read it.
LOST = frozenset({"gave_up", "unreadable", "queued", "passed"})
LOST_SKIPS = frozenset({"too_old"})
VERDICTS = ("order", "queued", "rejected", "skipped", "dup", "lost", "missed", "unread", "none")
# Settings by these names are secrets, or say who somebody is: named in the
# manifest as set or not, never with the value.
SECRET = re.compile(r"KEY|PASS|SESSION|TOKEN|HASH|SECRET|^MAIL_USER$|^MAIL_SELF$|^ADMIN_IDS$"
                    r"|^TG_API_ID$|^REDDIT_USER_AGENT$")
ROOT = Path(__file__).resolve().parent.parent


@dataclass
class Known:
    """What production did, for matching messages against."""
    orders: dict[str, tuple[int, str]] = field(default_factory=dict)  # link -> (id, tier)
    tiers: dict[int, str] = field(default_factory=dict)               # order id -> tier
    seen: dict[str, set[str]] = field(default_factory=dict)           # source -> external ids
    queued: dict[str, set[str]] = field(default_factory=dict)
    # (source, external id) -> (outcome, reason, order id)
    journal: dict[tuple[str, str], tuple[str, str | None, int | None]] = field(
        default_factory=dict)
    mail_seen: dict[str, int] = field(default_factory=dict)           # ledger key -> claimed at
    horizon: float = 0.0
    # When the database was last written: now for the live one, the moment of
    # the copy for a backup read later — what "the last --days" counts back from.
    made: float = 0.0


def _open(path: Path) -> sqlite3.Connection:
    if not path.exists():
        raise SystemExit(f"no database at {path}: run from the checkout the service"
                         " runs out of, or pass --db")
    # Read-only by the URI, not by care: this is the live database.
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    return db


def _tables(db: sqlite3.Connection) -> set[str]:
    return {r["name"] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _known(db: sqlite3.Connection) -> Known:
    tables = _tables(db)
    last = [db.execute("SELECT MAX(at) FROM seen").fetchone()[0]]
    if "journal" in tables:
        last.append(db.execute("SELECT MAX(updated) FROM journal").fetchone()[0])
    made = min(time.time(), max((x for x in last if x), default=time.time()))
    known = Known(horizon=made - HORIZON, made=made)
    for row in db.execute("SELECT id, payload, links FROM orders"):
        tier = json.loads(row["payload"]).get("tier", "a")
        known.tiers[row["id"]] = tier
        for link in json.loads(row["links"]):
            known.orders[link] = (row["id"], tier)
    for row in db.execute("SELECT source, external_id FROM seen"):
        known.seen.setdefault(row["source"], set()).add(row["external_id"])
    for row in db.execute("SELECT source, external_id FROM pending"):
        known.queued.setdefault(row["source"], set()).add(row["external_id"])
    if "journal" in tables:
        for row in db.execute("SELECT source, external_id, outcome, reason, order_id"
                              " FROM journal"):
            known.journal[(row["source"], row["external_id"])] = (
                row["outcome"], row["reason"], row["order_id"])
    if "mail_seen" in tables:
        known.mail_seen = {row["topic_id"]: row["at"]
                           for row in db.execute("SELECT topic_id, at FROM mail_seen")}
    return known


def _first_counted(db: sqlite3.Connection, source: str) -> int:
    """The start of the first day `source` was counted in `stats`: before it
    the bot did not know the feed — a forum or a thread added since — so
    nothing it shows from then was ever read. 0 when it never was, which
    leaves a feed nobody counts to show as missed."""
    if "stats" not in _tables(db):
        return 0
    day = db.execute("SELECT MIN(day) FROM stats WHERE source = ?", (source,)).fetchone()[0]
    if not day:
        return 0
    from src.tgparser.core import config
    return int(datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=config.tz()).timestamp())


def _prod(known: Known, source: str, ext: str, url: str, at: int, floor: int,
          unread: bool) -> dict:
    """What production did with one post a feed shows now. `floor` is when
    the feed was added — nothing before it was ever read — and `unread` says
    the post is newer than the reader's last complete read of the feed."""
    said = known.journal.get((source, ext))
    if ext in known.queued.get(source, ()):
        out = {"prod": "queued"}
    elif said is not None:
        # The post's own row first: a link several posts share — a forum
        # letter that names no topic is the board's address — is nobody's.
        outcome, reason, order_id = said
        if outcome in ("order", "dup", "hidden"):
            out = {"prod": "order", "order_id": order_id, "tier": known.tiers.get(order_id)}
        elif outcome in LOST or (outcome == "skipped" and reason in LOST_SKIPS):
            out = {"prod": "lost"}
        else:
            out = {"prod": "skipped" if outcome == "skipped" else "rejected"}
    elif url in known.orders:
        order_id, tier = known.orders[url]
        out = {"prod": "order", "order_id": order_id, "tier": tier}
    elif ext in known.seen.get(source, ()):
        out = {"prod": "rejected"}
    elif at < max(known.horizon, floor):
        out = {"prod": None}
    else:
        out = {"prod": "unread" if unread else "missed"}
    if said is not None:
        out.update(outcome=said[0], reason=said[1])
    return out


def _lean(post: Post) -> dict:
    """A post as a row replay.py and eval.py read: every field but `raw`."""
    return {k: v for k, v in dataclasses.asdict(post).items() if k != "raw"}


def _tally(rows: list[dict]) -> dict:
    return dict(Counter(str(row["prod"]).lower() for row in rows))


def _row(chat: sqlite3.Row, msg, text: str, known: Known) -> dict:
    at = int(msg.date.timestamp()) if msg.date else 0
    url = tg.link_for(chat["tg_id"], chat["username"], msg.id)
    return {
        # What replay.py reads, under the names it reads them by.
        "chat_id": chat["tg_id"],
        "chat": chat["title"],
        "username": chat["username"],
        "msg_id": msg.id,
        "sender": tg._sender_handle(msg),
        "date": at,
        "text": text,
        # Not read by replay.py, there for the analysis.
        "url": url,
        "mode": chat["mode"],
        "reply_to": msg.reply_to_msg_id,
        "forwarded": msg.fwd_from is not None,
        "media": type(msg.media).__name__ if msg.media else None,
        # The bot read the message once, when it was posted: an order written
        # into a placeholder afterwards was judged on the placeholder.
        "edited": int(msg.edit_date.timestamp()) if msg.edit_date else None,
        **_prod(known, tg.source_key(chat["tg_id"]), str(msg.id), url, at, chat["added_at"],
                msg.id > chat["cursor"]),
    }


async def _read(client, chat: sqlite3.Row, since: datetime, args) -> tuple[list, bool]:
    """The chat's messages since `since`, oldest first, and whether --limit cut
    it short. Newest first from Telegram, so a cut drops the oldest, not the
    most recent."""
    got = []
    async for msg in client.iter_messages(tg._peer(chat), limit=args.limit,
                                          wait_time=args.wait):
        if msg.date and msg.date < since:
            return got[::-1], False
        got.append(msg)
    return got[::-1], len(got) >= args.limit


async def _chat(client, chat: sqlite3.Row, since: datetime, known: Known, args, fh) -> dict:
    report = {"tg_id": chat["tg_id"], "title": chat["title"], "username": chat["username"],
              "mode": chat["mode"], "added_at": chat["added_at"], "cursor": chat["cursor"]}
    for attempt in (1, 2):
        try:
            messages, truncated = await _read(client, chat, since, args)
            break
        except FloodWaitError as exc:
            if attempt == 2 or exc.seconds > FLOOD_RETRY_MAX:
                report["error"] = f"flood wait {exc.seconds}s, skipped"
                return report
            print(f"    flood wait {exc.seconds}s, reading the chat again after it", flush=True)
            await asyncio.sleep(exc.seconds + 5)
        except Exception as exc:
            report["error"] = f"{type(exc).__name__}: {exc}"
            return report
    written, verdicts = 0, Counter()
    service = media_only = 0
    for msg in messages:
        if getattr(msg, "action", None) is not None:
            service += 1
            continue
        text = (msg.raw_text or "").strip()
        if not text:
            # Never reaches the pipeline: an order sent as a screenshot or a
            # file with no caption is lost at the reader. Counted, so the size
            # of that hole is known.
            media_only += msg.media is not None
            continue
        row = _row(chat, msg, text, known)
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        written += 1
        verdicts[str(row["prod"]).lower()] += 1
    fh.flush()
    report.update(messages=written, media_only=media_only, service=service,
                  truncated=truncated, prod=dict(verdicts))
    return report


def _bot_is_up(service: str) -> bool:
    if not shutil.which("systemctl"):
        return False
    return subprocess.run(["systemctl", "is-active", "--quiet", service]).returncode == 0


def _bot_is_down(service: str) -> bool:
    """The unit is installed on this machine and not running."""
    if not shutil.which("systemctl"):
        return False
    load = subprocess.run(["systemctl", "show", "-p", "LoadState", "--value", service],
                          capture_output=True, text=True, check=False).stdout.strip()
    return load == "loaded" and not _bot_is_up(service)


async def _telegram(db: sqlite3.Connection, known: Known, args, out: Path) -> list[dict]:
    chats = db.execute("SELECT * FROM sources ORDER BY title").fetchall()
    if args.chat:
        wanted = {c.lower().removeprefix("@") for c in args.chat}
        chats = [c for c in chats if str(c["tg_id"]) in wanted
                 or (c["username"] or "").lower() in wanted
                 or c["title"].lower() in wanted]
    if not chats:
        print("no Telegram chats to read")
        return []

    session = os.environ.get("TG_DUMP_SESSION") or tg.SESSION
    if not (tg.API_ID and tg.API_HASH and session):
        raise SystemExit("TG_API_ID, TG_API_HASH and TG_SESSION (or TG_DUMP_SESSION) are"
                         " needed: source the bot's .env first")
    if session == tg.SESSION and _bot_is_up(args.service):
        raise SystemExit(
            f"{args.service} is running on this same TG_SESSION, and two connections on one"
            " key can get it revoked. Stop it for the dump (sudo systemctl stop"
            f" {args.service}) or pass a second session as TG_DUMP_SESSION."
        )

    client = TelegramClient(StringSession(session), tg.API_ID, tg.API_HASH,
                            flood_sleep_threshold=120)
    await client.connect()
    try:
        if not await client.is_user_authorized():
            raise SystemExit("the session is not signed in: mint one with scripts/login.py")
        since = datetime.now(timezone.utc) - timedelta(days=args.days)
        print(f"reading {len(chats)} chat(s), {args.days} day(s) back,"
              f" at most {args.limit} messages each\n", flush=True)
        reports = []
        with (out / "telegram.jsonl").open("w", encoding="utf-8") as fh:
            for i, chat in enumerate(chats, 1):
                print(f"[{i}/{len(chats)}] {chat['title']}", flush=True)
                report = await _chat(client, chat, since, known, args, fh)
                reports.append(report)
                print("    " + _line(report), flush=True)
                await asyncio.sleep(args.wait)
        return reports
    finally:
        await client.disconnect()


def _line(report: dict) -> str:
    if "error" in report:
        return f"ERROR {report['error']}"
    prod = report["prod"]
    parts = [f"{report['messages']} msgs"]
    parts += [f"{k} {prod[k]}" for k in VERDICTS if prod.get(k)]
    if report["media_only"]:
        parts.append(f"media-only {report['media_only']}")
    if report["truncated"]:
        parts.append("CUT by --limit")
    return " · ".join(parts)


async def _hn(known: Known, db: sqlite3.Connection, args, out: Path) -> dict:
    """Every top-level comment of the threads the bot reads — this month's and
    last month's, as the adapter finds them — posted in the last --days. With
    the bot up: its place in a thread is in memory only, so "not read yet" is
    told by the clock, and a bot stopped for the dump would make every comment
    since the stop look missed."""
    from src.tgparser.sources.hn import adapter as hn
    from src.tgparser.sources.hn.api import Algolia, HNError

    if _bot_is_down(args.service):
        return {"error": f"{args.service} is stopped: start it and read HN with"
                         " --no-telegram --hn, or every comment since the stop is missed"}
    now = int(time.time())
    since = now - args.days * 86400
    # Posted since the last poll began may simply not have been read yet.
    fresh = now - hn.INTERVAL - 60
    # The first start reads MAX_AGE back, and nothing before that.
    first = _first_counted(db, hn.NAME)
    floor = first - hn.MAX_AGE if first else 0
    report: dict = {"threads": []}
    rows: list[dict] = []
    async with Algolia() as api:
        for thread in hn.selected():
            try:
                stories = await api.stories(thread, now - hn.LOOKBACK)
            except HNError as exc:
                report["threads"].append({"thread": thread.key, "error": str(exc)})
                continue
            for story in stories:
                try:
                    hits = await api.comments([story["id"]], max(since, story["created_at"] - 1))
                except HNError as exc:
                    report["threads"].append({"thread": thread.key, "story": story["id"],
                                              "error": str(exc)})
                    continue
                mine = []
                for hit in sorted(hits, key=lambda h: int(h.get("created_at_i") or 0)):
                    post = hn.normalize(hit, thread, story["title"])
                    if post is not None:
                        mine.append({**_lean(post), **_prod(
                            known, post.source, post.external_id, post.url, post.created_at,
                            floor, post.created_at >= fresh)})
                report["threads"].append({"thread": thread.key, "story": story["id"],
                                          "title": story["title"], "posts": len(mine),
                                          "prod": _tally(mine)})
                rows += mine
    _write(out / "hn.jsonl", rows)
    report.update(posts=len(rows), prod=_tally(rows))
    return report


def _mail(known: Known, db: sqlite3.Connection, args) -> tuple[dict, list[dict]]:
    """Every letter in the last --days, examined the way the reader examines
    it. Read-only: EXAMINE, BODY.PEEK and never CLOSE, as mailprobe.py. Mail
    that is no forum's and no LinkedIn's is counted and nothing more. A
    connection that drops part-way keeps what was read up to it."""
    import imaplib

    from src.tgparser.sources.mail import adapter as mail
    from src.tgparser.sources.mail import linkedin

    if not (mail.USER and mail.PASSWORD):
        return {"error": "MAIL_USER and MAIL_PASS are not set"}, []
    state = ({row["key"]: row["value"] for row in db.execute("SELECT key, value FROM mail_state")}
             if "mail_state" in _tables(db) else {})
    cursor = int(state.get("last_uid") or 0)
    # LinkedIn is read from when reading it was switched on; a forum from the
    # first day the bot counted it — a board added since was mail nobody's.
    li_since = int(state.get(mail.LI_SINCE) or 0)
    floors: dict[str, int] = {}
    since = (datetime.now(timezone.utc) - timedelta(days=args.days)).strftime("%d-%b-%Y")
    letters: Counter = Counter()
    rows: list[dict] = []
    report: dict = {"cursor": cursor}
    conn = imaplib.IMAP4_SSL(mail.HOST, mail.PORT, timeout=mail.TIMEOUT)
    try:
        conn.login(mail.USER, mail.PASSWORD)
        typ, _ = conn.select(mail.FOLDER, readonly=True)
        if typ != "OK":
            return {"error": f"cannot open {mail.FOLDER}: {typ}"}, []
        raw_validity = (conn.response("UIDVALIDITY")[1] or [b""])[0]
        validity = raw_validity.decode() if raw_validity else None
        report["uidvalidity"] = {"box": validity, "db": state.get("uidvalidity")}
        # A new numbering makes the cursor meaningless, and the bot re-baselines
        # at the newest letter: nothing in the box now will ever be read.
        renumbered = bool(validity and state.get("uidvalidity")
                          and validity != state["uidvalidity"])
        if renumbered:
            report["renumbered"] = True
            print("    UIDVALIDITY changed: the bot reads none of these letters", flush=True)
        typ, dat = conn.uid("SEARCH", None, "SINCE", since)
        uids = sorted(int(x) for x in dat[0].split()) if typ == "OK" and dat and dat[0] else []
        try:
            for uid in uids:
                typ, dat = conn.uid("FETCH", str(uid), "(BODY.PEEK[])")
                raw = next((p[1] for p in dat if isinstance(p, tuple) and len(p) > 1), b"") \
                    if typ == "OK" else b""
                if not raw:
                    letters["unfetched"] += 1
                    continue
                verdict, feed, posts = mail.examine(raw)
                letters[verdict] += 1
                if feed is None:
                    continue
                if not posts:
                    rows.append({"uid": uid, "verdict": verdict, "source": feed.source,
                                 "prod": "headers"})
                    continue
                alert = isinstance(feed, linkedin.Alert)
                if alert:
                    floor = li_since
                else:
                    floor = floors.setdefault(feed.source, _first_counted(db, feed.source))
                for post in posts:
                    key = linkedin.role_key(post) if alert else mail.topic_key(post)
                    said = _prod(known, post.source, post.external_id, post.url,
                                 post.created_at, floor, uid > cursor and not renumbered)
                    claimed = known.mail_seen.get(key)
                    # A role comes back once its claim is older than the TTL.
                    if said["prod"] in ("missed", None) and claimed is not None and (
                            not alert or claimed >= post.created_at - mail.LI_ROLE_TTL):
                        said["prod"] = "dup"
                    rows.append({"uid": uid, "verdict": verdict, "key": key, **_lean(post),
                                 **said})
        except (imaplib.IMAP4.error, OSError) as exc:
            report["error"] = f"at uid {uid} of {len(uids)} letters: {type(exc).__name__}: {exc}"
    finally:
        try:
            conn.logout()  # never close(): CLOSE is the command that expunges
        except (OSError, imaplib.IMAP4.error):
            pass
    posts_only = [row for row in rows if row["prod"] != "headers"]
    report.update(letters=dict(letters), posts=len(posts_only), prod=_tally(posts_only))
    return report, rows


# A multireddit's week of posts, at most, for its listing to reach that far back
# before Reddit's floor (a thousand entries; rd.FLOOR_AT is where an end counts
# as the floor) — and subreddits in one URL, at most.
GROUP_POSTS = 300
GROUP_SUBS = 50


def _pack(volumes: dict[str, int]) -> list[list[str]]:
    """Subreddits into multireddits whose week fits under the floor: first fit,
    busiest first — so a run cut short has checked the busiest. A guess, from
    the bot's own claims; a group that hits the floor anyway is split."""
    groups: list[tuple[int, list[str]]] = []
    for sub, n in sorted(volumes.items(), key=lambda kv: (-kv[1], kv[0])):
        for i, (total, members) in enumerate(groups):
            if total + n <= GROUP_POSTS and len(members) < GROUP_SUBS:
                groups[i] = (total + n, [*members, sub])
                break
        else:
            groups.append((n, [sub]))
    return [members for _, members in groups]


async def _reddit(known: Known, db: sqlite3.Connection, args, out: Path) -> dict:
    """Every post of the last --days in every subreddit the bot reads.

    The bot's own listing — all of them in one URL — reaches a few hours back
    before Reddit's floor, so the check reads them in groups small enough to
    reach the whole week, a page every REQUEST_GAP as the bot asks: hours for
    two hundred subreddits. Resumable: run it again with the same -o and the
    groups already read are skipped. On a copy read later, a post the bot
    found late — approved by a moderator, or by its hourly sweep — after the
    copy was made shows as missed: look it up before calling it lost."""
    from src.tgparser.sources.reddit import adapter as rd
    from src.tgparser.sources.reddit.rss import Reddit, RedditError, RedditFatal

    tables = _tables(db)
    if "reddit_subs" not in tables:
        return {"error": "no reddit_subs table: this database has never read Reddit"}
    subs = {row["name"]: int(row["added_at"]) for row in
            db.execute("SELECT name, added_at FROM reddit_subs ORDER BY added_at, name")}
    if args.reddit_sub:
        subs = {k: v for k, v in subs.items() if k in {x.lower().removeprefix("r/")
                                                       for x in args.reddit_sub}}
    mark = db.execute("SELECT at FROM reddit_read WHERE id = 1").fetchone() \
        if "reddit_read" in tables else None
    # Since the last complete poll began, less the slack the next one reads
    # back over: not necessarily read yet.
    unread_from = (int(mark["at"]) if mark else 0) - rd.SLACK
    since = known.made - args.days * 86400
    volumes = dict.fromkeys(subs, 0)
    for row in db.execute("SELECT source, COUNT(*) n FROM seen WHERE source LIKE 'reddit:%'"
                          " AND at >= ? GROUP BY source", (since,)):
        if (name := row["source"].split(":", 1)[1]) in volumes:
            volumes[name] = row["n"]
    done_file, rows_file = out / "reddit-done.json", out / "reddit.jsonl"
    done = set(json.loads(done_file.read_text())) if done_file.exists() else set()
    queue = _pack({k: v for k, v in volumes.items() if k not in done})
    asks = sum(-(-sum(volumes[s] for s in g) // 100) + 1 for g in queue)
    print(f"    {len(subs)} subreddits, {len(done)} done before, {len(queue)} group(s),"
          f" ~{asks} requests, ~{asks * rd.REQUEST_GAP / 3600:.1f}h", flush=True)
    report: dict = {"subreddits": len(subs), "since": int(since), "groups": [],
                    "incomplete": [], "short": []}
    last = [float("-inf")]
    # Groups whose listing ended short of the week once: an end under the floor
    # can be Reddit having a moment (the bot reads it so), asked once more.
    retried: set[tuple[str, ...]] = set()
    failures = 0

    async def pace() -> None:
        wait = last[0] + rd.REQUEST_GAP - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        last[0] = time.monotonic()

    # retries=0, and a failed page is a request of its own REQUEST_GAP later, as
    # the bot asks: a retry inside Reddit's window is how a 429 becomes a 403.
    async with Reddit((), user_agent=rd.USER_AGENT, retries=0) as api:
        while queue:
            group = queue.pop(0)
            api.subreddits = tuple(group)
            rows: list[dict] = []
            ids: set[str] = set()
            after, spare, tries, pages, oldest, stopped = "", [], 0, 0, None, "pages"
            while pages < args.reddit_pages:
                if oldest is not None and oldest < since:
                    stopped = "since"
                    break
                await pace()
                try:
                    batch = await api.entries(after)
                except RedditFatal as exc:
                    stopped = f"fatal: {exc}"
                    break
                except RedditError as exc:
                    tries += 1
                    if tries < 3:
                        continue
                    stopped = f"error: {exc}"
                    break
                tries = 0
                new = [entry for entry in batch if entry.get("id") and entry["id"] not in ids]
                if not new:
                    if after and spare:
                        # Empty after an entry that has left the listing since, as
                        # Reddit answers the end too: one further up tells them apart.
                        after = spare.pop()
                        continue
                    stopped = "end"
                    break
                pages += 1
                for entry in new:
                    ids.add(entry["id"])
                    post = rd.normalize(entry)
                    if post is None or post.source.split(":", 1)[1] not in subs:
                        continue
                    created = post.created_at
                    if created:
                        oldest = created if oldest is None else min(oldest, created)
                    if created and created < since:
                        continue
                    rows.append({**_lean(post), **_prod(
                        known, post.source, post.external_id, post.url, created,
                        subs[post.source.split(":", 1)[1]], created >= unread_from)})
                spare = [entry["id"] for entry in new[-1 - rd.SPARE:-1]]
                after = new[-1]["id"]
            else:
                if oldest is not None and oldest < since:
                    stopped = "since"
            # The floor, or a refusal of the whole URL: read the halves instead.
            floored = (stopped == "pages" or stopped.startswith("fatal")
                       or (stopped == "end" and len(ids) >= rd.FLOOR_AT))
            if floored and len(group) > 1:
                half = len(group) // 2
                queue[:0] = [group[:half], group[half:]]
                print(f"    {len(group)} subreddits reach only {_ago(oldest)} back:"
                      " split in two", flush=True)
                continue
            if stopped.startswith("error"):
                # Not done, nothing written: the next run with the same -o reads
                # the group again. Three in a row is Reddit refusing this address.
                report["incomplete"] += [{"sub": sub, "stopped": stopped} for sub in group]
                failures += 1
                print(f"    r/{group[0]}: {stopped}", flush=True)
                if failures >= 3:
                    report["error"] = (f"three groups in a row failed ({stopped}); run again"
                                       " later with the same -o to go on")
                    break
                continue
            failures = 0
            short = stopped == "end" and len(ids) < rd.FLOOR_AT
            if short and tuple(group) not in retried:
                retried.add(tuple(group))
                queue.append(group)
                continue
            report["groups"].append({"subs": len(group), "first": group[0], "pages": pages,
                                     "entries": len(ids), "oldest": oldest, "stopped": stopped})
            if short:
                # Ended twice before the week with fewer entries than the floor:
                # a subreddit that young or that quiet, most likely. Worth a look.
                report["short"] += [{"sub": sub, "reached": oldest} for sub in group]
            elif stopped != "since":
                # The floor with one subreddit in the URL, or a refusal of it:
                # what lay deeper than `oldest` was not checked.
                report["incomplete"] += [{"sub": sub, "reached": oldest, "stopped": stopped}
                                         for sub in group]
            with rows_file.open("a", encoding="utf-8") as fh:
                for row in rows:
                    fh.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
            done.update(group)
            done_file.write_text(json.dumps(sorted(done)))
            print(f"    r/{group[0]}{f' +{len(group) - 1}' if len(group) > 1 else ''}:"
                  f" {len(rows)} posts, {pages} page(s), {stopped} · {len(queue)} group(s) left",
                  flush=True)
    every = [json.loads(line) for line in rows_file.open(encoding="utf-8")] \
        if rows_file.exists() else []
    report.update(posts=len(every), prod=_tally(every))
    return report


def _ago(at: float | None) -> str:
    return "nothing" if at is None else f"{(time.time() - at) / 3600:.0f}h"


def _write(path: Path, rows: list[dict]) -> None:
    with path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")


def _rows(db: sqlite3.Connection, out: Path, name: str, query: str) -> int:
    """A query's rows to name.jsonl; nothing when its table is not there."""
    table = query.split(" FROM ", 1)[1].split()[0]
    rows = [dict(row) for row in db.execute(query)] if table in _tables(db) else []
    _write(out / f"{name}.jsonl", rows)
    return len(rows)


def _prompts(db: sqlite3.Connection, out: Path) -> dict[str, str]:
    """The prompts as this checkout sends them now, and every version kept."""
    from src.tgparser.core import llm

    now = {name: {"version": llm._version(text), "text": text}
           for name, text in llm.prompts().items()}
    kept = ([dict(row) for row in db.execute("SELECT version, text, at FROM prompts ORDER BY at")]
            if "prompts" in _tables(db) else [])
    (out / "prompts.json").write_text(json.dumps({"now": now, "kept": kept},
                                                 ensure_ascii=False, indent=2), encoding="utf-8")
    return {name: prompt["version"] for name, prompt in now.items()}


def _config() -> tuple[dict, list[str]]:
    """The settings .env.example knows, and every MODEL_*, as the environment
    has them — and which secrets are set, by name only."""
    example = ROOT / ".env.example"
    names = set(re.findall(r"^#?\s*([A-Z][A-Z0-9_]+)=", example.read_text(), re.MULTILINE)) \
        if example.exists() else set()
    names |= {k for k in os.environ if k.startswith("MODEL_")}
    present = sorted(k for k in names if k in os.environ)
    return ({k: os.environ[k] for k in present if not SECRET.search(k)},
            [k for k in present if SECRET.search(k) and os.environ[k]])


def _commit() -> str | None:
    try:
        return subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"], capture_output=True,
                              text=True, timeout=10, check=False).stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


def _journal(db: sqlite3.Connection, out: Path) -> Counter:
    """The whole journal, its JSON columns decoded; the outcomes counted per
    platform. Nothing when the database predates the journal."""
    outcomes = Counter()
    with (out / "journal.jsonl").open("w", encoding="utf-8") as fh:
        if "journal" not in _tables(db):
            return outcomes
        for row in db.execute("SELECT * FROM journal ORDER BY id"):
            item = dict(row)
            # `score` and `reply` only on the rows an older version wrote.
            for key in ("post", "stage1", "stage2", "dup", "score", "reply", "card"):
                if item.get(key):
                    item[key] = json.loads(item[key])
            fh.write(json.dumps(item, ensure_ascii=False) + "\n")
            outcomes[f"{row['source'].split(':', 1)[0]}:{row['outcome']}"] += 1
    return outcomes


def _orders(db: sqlite3.Connection, out: Path) -> int:
    # Where each card went: a group topic is a negative chat id, a DM a user's.
    cards: dict[int, dict[str, int]] = {}
    if "deliveries" in _tables(db):
        for row in db.execute("SELECT order_id, chat_id FROM deliveries"):
            card = cards.setdefault(row["order_id"], {"topics": 0, "dms": 0})
            card["topics" if row["chat_id"] < 0 else "dms"] += 1
    n = 0
    with (out / "orders.jsonl").open("w", encoding="utf-8") as fh:
        for row in db.execute("SELECT * FROM orders ORDER BY id"):
            fh.write(json.dumps({
                "id": row["id"],
                "created_at": row["created_at"],
                "client": row["client"],
                "links": json.loads(row["links"]),
                "text": row["text"],
                "payload": json.loads(row["payload"]),
                # «Отписал»: who wrote to the client. Absent before the column was.
                "pitched": json.loads(row["pitched"])
                if "pitched" in row.keys() and row["pitched"] else None,
                "card": cards.get(row["id"], {"topics": 0, "dms": 0}),
            }, ensure_ascii=False) + "\n")
            n += 1
    return n


def _stats(db: sqlite3.Connection, out: Path, days: int) -> Counter:
    """Every counter of the last `days` days to the file; the feed funnel summed."""
    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")
    funnel = Counter()
    with (out / "stats.jsonl").open("w", encoding="utf-8") as fh:
        for row in db.execute("SELECT day, source, kind, n FROM stats WHERE day >= ?"
                              " ORDER BY day, source, kind", (since,)):
            fh.write(json.dumps(dict(row), ensure_ascii=False) + "\n")
            # A feed is `platform:name`; the rest are platform- and process-wide.
            if ":" in row["source"]:
                funnel[row["kind"]] += row["n"]
    return funnel


def _mail_to(known: Known, db: sqlite3.Connection, args, out: Path) -> dict:
    report, rows = _mail(known, db, args)
    _write(out / "mail.jsonl", rows)
    return report


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--days", type=int, default=7, help="how far back to read (default 7)")
    ap.add_argument("--limit", type=int, default=3000,
                    help="most messages per chat, the newest kept (default 3000)")
    ap.add_argument("--chat", action="append",
                    help="only this chat: id, @username or exact title; repeatable")
    ap.add_argument("--wait", type=float, default=1.0,
                    help="seconds between history requests and between chats (default 1)")
    ap.add_argument("--db", type=Path, default=Path(os.environ.get("DB_PATH") or "tgparser.db"))
    ap.add_argument("-o", "--out", type=Path,
                    default=Path(f"dump-{datetime.now():%Y%m%d-%H%M}"))
    ap.add_argument("--service", default=os.environ.get("SERVICE", "tgparser"),
                    help="the systemd unit to check is stopped (default tgparser)")
    ap.add_argument("--no-telegram", action="store_true",
                    help="only the journal, orders and stats out of the database")
    ap.add_argument("--hn", action="store_true", help="the HN threads too, off Algolia")
    ap.add_argument("--mail", action="store_true", help="the mailbox too, over IMAP, read-only")
    ap.add_argument("--reddit", action="store_true",
                    help="the subreddits' listing too — not from the bot's own host")
    ap.add_argument("--reddit-pages", type=int, default=15,
                    help="pages of 100 per group of subreddits at most (default 15)")
    ap.add_argument("--reddit-sub", action="append",
                    help="only this subreddit; repeatable")
    args = ap.parse_args()

    # Other people's messages: nobody else on the box reads them.
    os.umask(0o077)
    db = _open(args.db)
    tables = _tables(db)
    args.out.mkdir(parents=True, exist_ok=True)

    reports: list[dict] = []
    if args.no_telegram:
        pass
    elif "sources" not in tables:
        print("no `sources` table: this database has never read Telegram")
    else:
        reports = asyncio.run(_telegram(db, _known(db), args, args.out))

    # Each on its own: one source that cannot be read must not cost the rest.
    sources: dict[str, dict] = {}
    for name, wanted, read in (
        ("hn", args.hn, lambda known: asyncio.run(_hn(known, db, args, args.out))),
        ("mail", args.mail, lambda known: _mail_to(known, db, args, args.out)),
        ("reddit", args.reddit, lambda known: asyncio.run(_reddit(known, db, args, args.out))),
    ):
        if not wanted:
            continue
        print(f"reading {name}", flush=True)
        try:
            sources[name] = read(_known(db))
        except Exception as exc:
            sources[name] = {"error": f"{type(exc).__name__}: {exc}"}
        print("    " + " · ".join(f"{k} {v}" for k, v in sources[name].get("prod", {}).items())
              + (f" ERROR {sources[name]['error']}" if "error" in sources[name] else ""),
              flush=True)

    journal = _journal(db, args.out)
    orders = _orders(db, args.out)
    funnel = _stats(db, args.out, max(args.days, 28))
    pending = _rows(db, args.out, "pending", "SELECT id, source, external_id, at, stage, order_id,"
                    " fails, strikes, not_before FROM pending ORDER BY id")
    blocked = _rows(db, args.out, "blocked", "SELECT * FROM blocked ORDER BY at")
    try:
        prompts = _prompts(db, args.out)
    except Exception as exc:
        prompts = {"error": f"{type(exc).__name__}: {exc}"}
    config, secrets = _config()

    total = Counter()
    for r in reports:
        total.update(r.get("prod", {}))
    manifest = {
        "made_at": int(time.time()),
        "days": args.days,
        "limit": args.limit,
        "db": str(args.db),
        "session": "TG_DUMP_SESSION" if os.environ.get("TG_DUMP_SESSION") else "TG_SESSION",
        "commit": _commit(),
        "config": config,
        "secrets_set": secrets,
        "prompts": prompts,
        "chats": reports,
        "messages": sum(r.get("messages", 0) for r in reports),
        "prod": dict(total),
        "sources": sources,
        "orders": orders,
        "pending": pending,
        "blocked": blocked,
        "journal": dict(sorted(journal.items())),
        "funnel": {k: funnel[k] for k in sorted(funnel, key=lambda k: (
            FUNNEL.index(k) if k in FUNNEL else len(FUNNEL), k))},
    }
    (args.out / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    archive = args.out.parent / f"{args.out.name}.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(args.out, arcname=args.out.name)

    print(f"\n=== {manifest['messages']} messages from {len(reports)} chat(s),"
          f" {orders} orders, funnel over {max(args.days, 28)} days ===")
    for k in VERDICTS:
        if total.get(k):
            print(f"  {k:<9} {total[k]}")
    missed = sum(report.get(k, 0) for report in (total, *(r.get("prod", {})
                                                         for r in sources.values()))
                 for k in ("missed", "lost"))
    for name, report in sources.items():
        print(f"  {name}: " + " · ".join(f"{k} {v}" for k, v in report.get("prod", {}).items())
              + (f" ERROR {report['error']}" if "error" in report else ""))
    if missed:
        print(f"  ^ {missed} missed or lost — read by nobody, or never judged: look at these"
              " first")
    print("  funnel: " + " → ".join(f"{k} {v}" for k, v in manifest["funnel"].items()))
    if journal:
        print(f"  journal: {sum(journal.values())} posts, "
              + " · ".join(f"{k} {v}" for k, v in sorted(journal.items())))
    if failed := [r for r in reports if "error" in r]:
        print(f"  {len(failed)} chat(s) failed, see manifest.json")
    print(f"\nwrote {args.out}/ and {archive}")


if __name__ == "__main__":
    main()
