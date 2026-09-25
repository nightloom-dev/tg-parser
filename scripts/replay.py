"""Prompt-tuning harness: capture real chat messages, then run them through the
real pipeline offline.

    # 1. capture (needs a working TG_SESSION)
    uv run python scripts/replay.py dump @some_freelance_chat -n 500 -o samples.jsonl

    # 2. replay as many times as you like while editing prompts
    uv run python scripts/replay.py run samples.jsonl

A capture from any other source works the same way: a row that carries its own
`source`, `external_id` and `url` is replayed as that post, whatever platform it
came from. scripts/hnprobe.py writes rows like that for Hacker News, and
scripts/mailprobe.py -o for the forum boards in the mailbox.

It is safe to run with the production .env sourced for the provider key: the
run always goes into replay.db (or REPLAY_DB) with DRY_RUN on, whatever .env says.

Replay drives the actual pipeline module — batching, both LLM stages, dedup, the
score and the drafted reply — so what it prints is what the bot would have
posted. Nothing is sent.
"""

import argparse
import asyncio
import dataclasses
import json
import os
import sys
from collections import defaultdict, deque
from pathlib import Path

# Shadow mode and a scratch database, so a replay never touches production
# state or Telegram. Forced, not defaulted: the provider key usually comes from
# sourcing .env, which names the production DB_PATH and may well say DRY_RUN=0 —
# and a replay written into the live `orders` table folds tomorrow's real
# reposts into cards nobody was ever sent. REPLAY_DB picks another scratch file.
os.environ["DRY_RUN"] = "1"
os.environ["DB_PATH"] = os.environ.get("REPLAY_DB") or "replay.db"
# Placeholder token: the delivery module builds its Bot at import time and
# never connects here.
os.environ.setdefault("BOT_TOKEN", "123456:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw")
os.environ.setdefault("ADMIN_IDS", "0")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import logging  # noqa: E402

from src.tgparser.core import notify, pipeline, profile, store  # noqa: E402
from src.tgparser.core.config import cfg  # noqa: E402
from src.tgparser.core.models import Post  # noqa: E402
from src.tgparser.delivery import telegram as delivery  # noqa: E402
from src.tgparser.sources.telegram import adapter as tg  # noqa: E402

# The same wiring __main__ does. Under DRY_RUN the delivery module logs the card
# it would have sent, which is the entire output of a replay.
notify.deliver, notify.refresh, notify.alert = (
    delivery.deliver, delivery.refresh, delivery.alert
)

reader = tg.TelegramSource()
# What a normalised row may carry. `raw` is the row itself.
_POST_FIELDS = frozenset(f.name for f in dataclasses.fields(Post)) - {"raw"}


async def dump(ref: str, limit: int, out: Path) -> None:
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
                # When it was posted: the score reads it to tell a stale order.
                "date": int(msg.date.timestamp()) if msg.date else 0,
                "text": text,
            }, ensure_ascii=False) + "\n")
            written += 1
    print(f"wrote {written} messages to {out}")
    await reader.client.disconnect()


async def run(path: Path) -> None:
    store.connect()
    profile.validate()
    # The scratch database outlives a run, and a run cut short leaves its queue
    # behind: this run reads this capture and nothing else. Its orders too — left
    # in, a second replay of the same capture folds every post into the first
    # run's orders as an exact repost, the prompt being tuned is never asked,
    # and the table at the end reports the old run's verdicts as this one's.
    for table in ("pending", "deliveries", "orders"):
        store.conn().execute(f"DELETE FROM {table}")
    store.conn().commit()
    context: dict[int, deque[str]] = defaultdict(lambda: deque(maxlen=cfg.context_size + 1))
    counts: dict[str, int] = defaultdict(int)

    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]
    for row in rows:
        if "source" in row:
            # Already a normalised post, context and all — another platform's
            # capture, which has no chat to rebuild the context from. Every
            # field the row has, so a field the probes start writing is read
            # without a line here.
            data = {k: row[k] for k in _POST_FIELDS if k in row}
            data["external_id"] = str(data["external_id"])
            data["context"] = tuple(data.get("context") or ())
            pipeline.enqueue(Post(**data, raw=row))
            counts[row["source"]] += 1
            continue
        ctx = context[row["chat_id"]]
        # Straight onto the queue rather than through pipeline.sink: a replay is
        # run over the same capture again and again, and the claim ledger would
        # throw every message away after the first pass. A message captured
        # twice is queued once, the way the bot would have read it.
        pipeline.enqueue(Post(
            source=tg.source_key(row["chat_id"]),
            external_id=str(row["msg_id"]),
            text=row["text"],
            url=tg.link_for(row["chat_id"], row.get("username"), row["msg_id"]),
            author=row.get("sender"),
            # Captures made before the date was recorded score as "posted: unknown".
            created_at=row.get("date", 0),
            context=tuple(ctx),
            raw=row,
        ))
        ctx.append(row["text"])
        counts[row["chat"] or "?"] += 1

    print(f"replaying {len(rows)} messages from {len(counts)} feed(s)\n")
    worker = asyncio.create_task(pipeline.run())
    # A post leaves the queue only once it is finished with — stage 2, the
    # draft, the score and the card logged — so an empty queue is the end of
    # the run, not the end of stage 1. A provider that is down holds it here
    # until it is back, the same as it holds the bot. A post stage 2 struck out
    # on would be tried again in hours; the run does not wait for those.
    while store.conn().execute(
        "SELECT COUNT(*) FROM pending WHERE stage = 0 OR strikes < ?", (pipeline.STRIKES,)
    ).fetchone()[0]:
        await asyncio.sleep(0.5)
    worker.cancel()

    orders = store.recent_orders(10**9)
    print(f"\n=== {len(orders)} distinct orders out of {len(rows)} messages ===")
    _verdicts([row for row in rows if "source" in row])


def _verdicts(rows: list[dict]) -> None:
    """One line per normalised post: the order it became, or a dash.

    A board read by mail is a few dozen topics, and the question a replay of
    one answers is which of them would have reached the chat — the log above
    says why, this says what. Matched by link, which is what a card keeps.
    """
    if not rows:
        return
    by_link = {}
    for order in store.conn().execute("SELECT id, payload, links FROM orders"):
        for link in json.loads(order["links"]):
            by_link[link] = order
    print("\n=== per post: order · tier · score, or — for not delivered ===")
    for row in rows:
        first = (row["text"].splitlines() or [""])[0][:90]
        order = by_link.get(row["url"])
        if order is None:
            print(f"  {'—':<6} {'':7}     {first}")
            continue
        payload = json.loads(order["payload"])
        score = (payload.get("score") or {}).get("n", "?")
        print(f"  #{order['id']:<5} {payload.get('tier', 'a')} · {score}/5     {first}")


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
