"""Prompt-tuning harness: capture real chat messages, then run them through the
real pipeline offline.

    # 1. capture (needs a working TG_SESSION)
    uv run python scripts/replay.py dump @some_freelance_chat -n 500 -o samples.jsonl

    # 2. replay as many times as you like while editing prompts
    uv run python scripts/replay.py run samples.jsonl

Replay drives the actual pipeline module — batching, both LLM stages, dedup and
the drafted reply — so what it prints is what the bot would have posted. Nothing
is sent.
"""

import argparse
import asyncio
import json
import os
import sys
from collections import defaultdict, deque
from pathlib import Path

# Shadow mode and a scratch database, so a replay never touches production
# state or Telegram. Placeholder token: bot.py builds its Bot at import time
# and never connects here.
os.environ.setdefault("DRY_RUN", "1")
os.environ.setdefault("DB_PATH", "replay.db")
os.environ.setdefault("BOT_TOKEN", "123456:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw")
os.environ.setdefault("ADMIN_IDS", "0")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import logging  # noqa: E402

from src.tgparser import db, pipeline, reader  # noqa: E402
from src.tgparser.config import cfg  # noqa: E402


async def dump(ref: str, limit: int, out: Path) -> None:
    await reader.init().start()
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
                "sender": reader._sender_handle(msg),
                "text": text,
            }, ensure_ascii=False) + "\n")
            written += 1
    print(f"wrote {written} messages to {out}")
    await reader.client.disconnect()


async def run(path: Path) -> None:
    db.connect()
    context: dict[int, deque[str]] = defaultdict(lambda: deque(maxlen=cfg.context_size + 1))
    counts: dict[str, int] = defaultdict(int)

    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]
    for row in rows:
        ctx = context[row["chat_id"]]
        await reader.queue.put({
            "text": row["text"],
            "context": list(ctx),
            "link": reader.link_for(row["chat_id"], row.get("username"), row["msg_id"]),
            "sender": row.get("sender"),
            "chat": row.get("chat"),
            "tg_id": row["chat_id"],
        })
        ctx.append(row["text"])
        counts[row["chat"] or "?"] += 1

    print(f"replaying {len(rows)} messages from {len(counts)} chat(s)\n")
    worker = asyncio.create_task(pipeline.run())
    while not reader.queue.empty():
        await asyncio.sleep(0.5)
    # Let in-flight stage-2 calls land, plus one draft per new order — a card is
    # only logged once its draft has come back, so cutting this short would hide
    # orders the run did find. REPLY_TIERS= skips that half entirely.
    await asyncio.sleep(20 + (cfg.reply_timeout if cfg.reply_tiers else 0))
    worker.cancel()

    orders = db.recent_orders(10**9)
    print(f"\n=== {len(orders)} distinct orders out of {len(rows)} messages ===")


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
