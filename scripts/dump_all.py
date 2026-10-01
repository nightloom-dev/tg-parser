"""Dump what the bot reads, with what it did with each message, for testing
the prompts against real traffic.

Run on the VPS, from the checkout the service runs out of, with its .env:

    set -a && . ./.env && set +a
    sudo systemctl stop tgparser          # or TG_DUMP_SESSION, see below
    uv run python scripts/dump_all.py --days 14
    sudo systemctl start tgparser

It writes dump-<stamp>/ and dump-<stamp>.tar.gz beside it; the archive is the
one file to copy off the box.

  telegram.jsonl  every message with text from every chat in `sources`, oldest
                  first per chat, in the row shape `scripts/replay.py run` reads
                  — plus `prod`, what production did with it (below)
  journal.jsonl   the `journal` table, every source: each post's text, what
                  each stage made of it, which model said so, under which
                  prompt — the rejected ones included
  orders.jsonl    the `orders` table: what got through, its text and payload
  stats.jsonl     the daily counters, the funnel stage by stage
  manifest.json   per chat: read, media without text, verdicts, errors

`prod` is read out of the production database, which is opened read-only:

  order     it became an order, or was folded into one (`order_id`, `tier`)
  queued    still in `pending`, waiting for a verdict
  rejected  read, and dropped by stage 1 or stage 2, or its author was blocked
            — `outcome` says which when the journal has it (`skipped` with
            reason `blocked` for a block); these are the ones to check for
            lost orders
  unread    above the chat's cursor: posted after the bot last read the chat,
            e.g. while it was stopped for this dump
  missed    below the cursor and never read — the reader lost it
  null      too old to tell: claims are kept a week, and nothing posted before
            the chat was added was ever read

When the journal has the message, `outcome` and `reason` carry its exact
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
"""

import argparse
import asyncio
import json
import os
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
from src.tgparser.sources.telegram import adapter as tg  # noqa: E402

# A claim older than this may already be pruned, so a message this old that is
# not in `seen` says nothing. Two sweeps short of CLAIM_KEEP, since the sweep
# runs hourly and the claim is written a poll after the message.
HORIZON = store.CLAIM_KEEP - 2 * store.PRUNE_INTERVAL
# The funnel as /stats reads it, in pipeline order.
FUNNEL = ("seen", "cheap", "passed", "smart", "orders", "maybe", "pitched", "dupes",
          "blocked", "dropped", "unparsed", "failed")
# A flood wait longer than Telethon sleeps through on its own (120 s) is slept
# once more, up to this, and the chat read again; beyond it the chat is skipped.
FLOOD_RETRY_MAX = 900


@dataclass
class Known:
    """What production did, for matching messages against."""
    orders: dict[str, tuple[int, str]] = field(default_factory=dict)  # link -> (id, tier)
    seen: dict[str, set[str]] = field(default_factory=dict)           # source -> external ids
    queued: dict[str, set[str]] = field(default_factory=dict)
    journal: dict[tuple[str, str], tuple[str, str | None]] = field(default_factory=dict)
    horizon: float = 0.0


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
    known = Known(horizon=time.time() - HORIZON)
    for row in db.execute("SELECT id, payload, links FROM orders"):
        tier = json.loads(row["payload"]).get("tier", "a")
        for link in json.loads(row["links"]):
            known.orders[link] = (row["id"], tier)
    for row in db.execute("SELECT source, external_id FROM seen"):
        known.seen.setdefault(row["source"], set()).add(row["external_id"])
    for row in db.execute("SELECT source, external_id FROM pending"):
        known.queued.setdefault(row["source"], set()).add(row["external_id"])
    if "journal" in _tables(db):
        for row in db.execute("SELECT source, external_id, outcome, reason FROM journal"
                              " WHERE source LIKE 'telegram:%'"):
            known.journal[(row["source"], row["external_id"])] = (row["outcome"], row["reason"])
    return known


def _verdict(known: Known, chat: sqlite3.Row, msg_id: int, at: int, url: str) -> dict:
    said = known.journal.get((tg.source_key(chat["tg_id"]), str(msg_id)))
    out = _prod(known, chat, msg_id, at, url)
    if said is not None:
        out.update(outcome=said[0], reason=said[1])
    return out


def _prod(known: Known, chat: sqlite3.Row, msg_id: int, at: int, url: str) -> dict:
    if url in known.orders:
        order_id, tier = known.orders[url]
        return {"prod": "order", "order_id": order_id, "tier": tier}
    if at < max(known.horizon, chat["added_at"]):
        return {"prod": None}
    key, ext = tg.source_key(chat["tg_id"]), str(msg_id)
    if ext in known.queued.get(key, ()):
        return {"prod": "queued"}
    if ext in known.seen.get(key, ()):
        return {"prod": "rejected"}
    if msg_id > chat["cursor"]:
        return {"prod": "unread"}
    return {"prod": "missed"}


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
        **_verdict(known, chat, msg.id, at, url),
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
    parts += [f"{k} {prod[k]}" for k in ("order", "rejected", "missed", "unread", "queued", "none")
              if prod.get(k)]
    if report["media_only"]:
        parts.append(f"media-only {report['media_only']}")
    if report["truncated"]:
        parts.append("CUT by --limit")
    return " · ".join(parts)


def _journal(db: sqlite3.Connection, out: Path) -> Counter:
    """The whole journal, its JSON columns decoded; the outcomes counted per
    platform. Nothing when the database predates the journal."""
    outcomes = Counter()
    with (out / "journal.jsonl").open("w", encoding="utf-8") as fh:
        if "journal" not in _tables(db):
            return outcomes
        for row in db.execute("SELECT * FROM journal ORDER BY id"):
            item = dict(row)
            for key in ("post", "stage1", "stage2", "dup"):
                if item.get(key):
                    item[key] = json.loads(item[key])
            fh.write(json.dumps(item, ensure_ascii=False) + "\n")
            outcomes[f"{row['source'].split(':', 1)[0]}:{row['outcome']}"] += 1
    return outcomes


def _orders(db: sqlite3.Connection, out: Path) -> int:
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


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--days", type=int, default=14, help="how far back to read (default 14)")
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

    journal = _journal(db, args.out)
    orders = _orders(db, args.out)
    funnel = _stats(db, args.out, max(args.days, 28))

    total = Counter()
    for r in reports:
        total.update(r.get("prod", {}))
    manifest = {
        "made_at": int(time.time()),
        "days": args.days,
        "limit": args.limit,
        "db": str(args.db),
        "session": "TG_DUMP_SESSION" if os.environ.get("TG_DUMP_SESSION") else "TG_SESSION",
        "chats": reports,
        "messages": sum(r.get("messages", 0) for r in reports),
        "prod": dict(total),
        "orders": orders,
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
    for k in ("order", "rejected", "missed", "unread", "queued", "none"):
        if total.get(k):
            print(f"  {k:<9} {total[k]}")
    if total.get("missed"):
        print("  ^ read by nobody while the bot was up: worth a look first")
    print("  funnel: " + " → ".join(f"{k} {v}" for k, v in manifest["funnel"].items()))
    if journal:
        print(f"  journal: {sum(journal.values())} posts, "
              + " · ".join(f"{k} {v}" for k, v in sorted(journal.items())))
    if failed := [r for r in reports if "error" in r]:
        print(f"  {len(failed)} chat(s) failed, see manifest.json")
    print(f"\nwrote {args.out}/ and {archive}")


if __name__ == "__main__":
    main()
