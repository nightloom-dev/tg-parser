"""Prompt-tuning harness: capture real chat messages, then run them through the
real pipeline offline.

    # 1. capture (needs a working TG_SESSION, or TG_DUMP_SESSION)
    uv run python scripts/replay.py dump @some_freelance_chat -n 500 -o samples.jsonl

    # 2. replay as many times as you like while editing prompts
    uv run python scripts/replay.py run samples.jsonl

A capture from any other source works the same way: a row that carries its own
`source`, `external_id` and `url` is replayed as that post, whatever platform it
came from. scripts/hnprobe.py writes rows like that for Hacker News,
scripts/boardprobe.py -o for the job boards, and scripts/mailprobe.py -o for
the forum boards in the mailbox.

It is safe to run with the production .env sourced for the provider key: the
run always goes into replay-scratch.db (or REPLAY_DB) with DRY_RUN on, whatever
.env says.

The capture is not, on the bot's own TG_SESSION while the bot is connected:
two clients on one session can get it revoked (AUTH_KEY_DUPLICATED), and the
bot is logged out until a new one is minted. So `dump` refuses while a bot
runs on this machine on the database the sourced .env names (it holds a lock
beside it, __main__._only_one) — run it from the checkout, where the bot's
relative DB_PATH points. Stop the bot for the capture, or mint a second
session with scripts/login.py and pass it as TG_DUMP_SESSION. A bot on
another machine is not detected: never capture on its session from there.

Replay drives the actual pipeline module — batching, both LLM stages and
dedup — so what it prints is what the bot would have posted.
Nothing is sent. At the end it reads the journal back: how many posts ended
where, and for a capture of normalised posts, what became of each one.
The journal in the scratch database has the rest — which model said what. To
measure the gates against a labelled set instead, see scripts/eval.py.
"""

import argparse
import asyncio
import json
import os
import sys
from collections import Counter
from pathlib import Path

# Shadow mode and a scratch database, so a replay never touches production
# state or Telegram. Forced, not defaulted: the provider key usually comes from
# sourcing .env, which names the production DB_PATH and may well say DRY_RUN=0 —
# and a replay written into the live `orders` table folds tomorrow's real
# reposts into cards nobody was ever sent. REPLAY_DB picks another scratch file.
os.environ["DRY_RUN"] = "1"
# The bot's own database, as the sourced .env names it: a bot running on it
# holds a lock beside it, and its TG_SESSION is not for a capture meanwhile.
LIVE_DB = os.environ.get("DB_PATH") or "tgparser.db"
# A name git ignores. replay.db, the name it had, is a file the repo tracks,
# and a replay on the box left the checkout modified, which the deploy's pull
# and its rollback then refuse to overwrite.
os.environ["DB_PATH"] = os.environ.get("REPLAY_DB") or "replay-scratch.db"
# A capture's own session, minted with scripts/login.py, as dump_all.py takes
# it: the bot stays up on its own.
DUMP_SESSION = os.environ.get("TG_DUMP_SESSION", "")
if DUMP_SESSION:
    os.environ["TG_SESSION"] = DUMP_SESSION
# The per-post table at the end is read out of the journal, so it is kept here
# whatever the production .env says about keeping one.
os.environ["JOURNAL_DAYS"] = "14"
# Placeholder token: the delivery module builds its Bot at import time and
# never connects here.
os.environ.setdefault("BOT_TOKEN", "123456:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw")
os.environ.setdefault("ADMIN_IDS", "0")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import logging  # noqa: E402

import capture  # noqa: E402
from src.tgparser.core import notify, pipeline, store  # noqa: E402
from src.tgparser.delivery import telegram as delivery  # noqa: E402
from src.tgparser.sources.telegram import adapter as tg  # noqa: E402

# The same wiring __main__ does. Under DRY_RUN the delivery module logs the card
# it would have sent, which is the entire output of a replay.
notify.deliver, notify.alert = delivery.deliver, delivery.alert

reader = tg.TelegramSource()


def _bot_runs_on(db_path: str) -> bool:
    """A bot on this machine holds the lock beside `db_path`."""
    try:
        import fcntl
    except ImportError:
        return False
    try:
        with open(db_path + ".lock") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except FileNotFoundError:
        return False
    except BlockingIOError:
        return True
    return False


async def dump(ref: str, limit: int, out: Path) -> None:
    if not DUMP_SESSION and _bot_runs_on(LIVE_DB):
        raise SystemExit(
            f"a tg-parser is running on {LIVE_DB}, on this same TG_SESSION, and two"
            " connections on one key can get it revoked. Stop it for the capture (sudo"
            " systemctl stop tgparser) or pass a second session as TG_DUMP_SESSION"
            " (scripts/login.py mints one).")
    await reader.client.start()
    ref = ref.removeprefix("https://").removeprefix("t.me/").removeprefix("@")
    entity = await reader.client.get_entity(ref)
    from telethon import utils

    chat_id = utils.get_peer_id(entity)
    written = 0
    with out.open("w", encoding="utf-8") as fh:
        async for msg in reader.client.iter_messages(entity, limit=limit, reverse=True):
            text = (msg.raw_text or "").strip()
            if not text:
                continue
            fh.write(json.dumps({
                "chat_id": chat_id,
                "chat": utils.get_display_name(entity),
                "username": getattr(entity, "username", None),
                "msg_id": msg.id,
                "sender": tg._sender_handle(msg),
                # When it was posted: the card's footer says so.
                "date": int(msg.date.timestamp()) if msg.date else 0,
                "text": text,
            }, ensure_ascii=False) + "\n")
            written += 1
    print(f"wrote {written} messages to {out}")
    await reader.client.disconnect()


async def run(path: Path) -> None:
    store.connect()
    # The scratch database outlives a run, and a run cut short leaves its queue
    # behind: this run reads this capture and nothing else. Its orders too — left
    # in, a second replay of the same capture folds every post into the first
    # run's orders as an exact repost, the prompt being tuned is never asked,
    # and the table at the end reports the old run's verdicts as this one's.
    for table in ("pending", "deliveries", "orders", "journal"):
        store.conn().execute(f"DELETE FROM {table}")
    store.conn().commit()

    rows = capture.read(path)
    # Straight onto the queue rather than through pipeline.sink: a replay is
    # run over the same capture again and again, and the claim ledger would
    # throw every message away after the first pass. A message captured twice
    # is queued once, the way the bot would have read it.
    for post in capture.posts(rows):
        pipeline.enqueue(post)
    feeds = Counter(capture.feed(row) for row in rows)

    print(f"replaying {len(rows)} messages from {len(feeds)} feed(s)\n")
    worker = asyncio.create_task(pipeline.run())
    # A post leaves the queue only once it is finished with — stage 2 and the
    # card logged — so an empty queue is the end of
    # the run, not the end of stage 1. A provider that is down holds it here
    # until it is back, the same as it holds the bot. A post stage 2 struck out
    # on would be tried again in hours; the run does not wait for those.
    while store.conn().execute(
        "SELECT COUNT(*) FROM pending WHERE stage = 0 OR strikes < ?", (pipeline.STRIKES,)
    ).fetchone()[0]:
        await asyncio.sleep(0.5)
    worker.cancel()

    # Every order of this run: the table was emptied for it.
    orders = store.conn().execute("SELECT COUNT(*) FROM orders").fetchone()[0]
    print(f"\n=== {orders} distinct orders out of {len(rows)} messages ===")
    outcomes = Counter(r["outcome"] for r in store.conn().execute("SELECT outcome FROM journal"))
    print("  " + " · ".join(f"{k} {n}" for k, n in outcomes.most_common()))
    _verdicts(rows)


def _verdicts(rows: list[dict]) -> None:
    """One line per normalised post: the order it became, or what stopped it.

    A board read by mail is a few dozen topics, and the question a replay of
    one answers is which of them would have reached the chat — the log above
    says why, this says what. Read out of the journal.

    The posts are the ones capture.posts made of the rows, not the rows: a
    row of dump_all.py's mail.jsonl for a letter that made no post has a
    source and no text, and read as a post it stopped the run here, at its
    last step, with every post already replayed.
    """
    posts = [post for post in capture.posts(rows) if "source" in post.raw]
    if not posts:
        return
    print("\n=== per post: order · tier, or the stage that stopped it ===")
    for post in posts:
        first = (post.text.splitlines() or [""])[0][:90]
        said = store.journal_row(post.source, post.external_id)
        if said is None:
            print(f"  {'?':<22} {first}")
            continue
        if said["order_id"] and said["outcome"] in ("order", "dup"):
            order = store.get_order(said["order_id"])
            payload = json.loads(order["payload"]) if order else {}
            mark = f"#{said['order_id']} {payload.get('tier', 'a')}"
            if said["outcome"] == "dup":
                mark = f"dup of #{said['order_id']}"
            print(f"  {mark:<22} {first}")
            continue
        why = said["outcome"] + (f":{said['reason']}" if said["reason"] else "")
        print(f"  {why:<22} {first}")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)-7s %(name)s: %(message)s")
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    d = sub.add_parser("dump", help="capture real messages from a chat")
    d.add_argument("chat")
    d.add_argument("-n", "--limit", type=int, default=300)
    d.add_argument("-o", "--out", type=Path, default=Path("samples.jsonl"))

    r = sub.add_parser("run", help="replay a capture through the pipeline")
    r.add_argument("path", type=Path)

    args = ap.parse_args()
    if args.cmd == "dump":
        asyncio.run(dump(args.chat, args.limit, args.out))
    else:
        asyncio.run(run(args.path))


if __name__ == "__main__":
    main()
