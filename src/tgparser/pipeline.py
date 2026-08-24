"""Queue consumer: batch classify -> parse -> dedup -> notify.

Stage 2 tiers what it parses: tier A is a clean order and goes everywhere, tier B
is doubtful and goes to private chats only. Anything rejected for a reason in
llm.DROP_REASONS is not delivered at all.
"""

import asyncio
import json
import logging
import re
from collections import Counter
from difflib import SequenceMatcher

from . import bot, db, llm, reader
from .config import cfg

log = logging.getLogger(__name__)

_parse_slots = asyncio.Semaphore(5)
_publish_lock = asyncio.Lock()

_JUNK = re.compile(r"[^\w\s]+", re.UNICODE)
_SPACE = re.compile(r"\s+")


def normalize(payload: dict) -> str:
    """Fingerprint text for fuzzy matching. Built from parsed fields rather than
    raw message text: reposts are reworded, but their extracted fields are not."""
    parts = [
        str(payload.get("role") or ""),
        " ".join(payload.get("stack") or []),
        str(payload.get("description") or ""),
    ]
    text = _JUNK.sub(" ", " ".join(parts).lower())
    return _SPACE.sub(" ", text).strip()[:400]


def find_duplicate(norm: str) -> int | None:
    # ponytail: linear scan over the dedup window. Fine at 10-50 orders per
    # 30 min; swap in embeddings + a vector index only if the window grows.
    for row in db.recent_orders(cfg.dedup_window):
        matcher = SequenceMatcher(None, norm, row["norm"])
        if matcher.quick_ratio() < cfg.dedup_ratio:
            continue
        if matcher.ratio() >= cfg.dedup_ratio:
            return int(row["id"])
    return None


async def _publish(payload: dict, link: str, tg_id: int) -> None:
    norm = normalize(payload)
    if not norm:
        return
    async with _publish_lock:
        existing = find_duplicate(norm)
        if existing is None:
            order_id = db.insert_order(norm, payload, [link])
            db.bump(tg_id, "orders" if payload.get("tier") == "a" else "maybe")
            await bot.deliver(order_id, payload, [link])
            return
        links = db.append_link(existing, link)
        db.bump(tg_id, "dupes")
    if links:
        row = db.get_order(existing)
        if row:
            await bot.refresh(existing, json.loads(row["payload"]), links)


async def _handle(item: dict) -> None:
    async with _parse_slots:
        db.bump(item["tg_id"], "smart")
        payload = await llm.parse(item["context"], item["text"])
    if payload is None:
        # Not an offer of work at all. Counted, because a source that produces
        # nothing but these is the source worth removing.
        db.bump(item["tg_id"], "dropped")
        return
    if reason := payload.get("reject"):
        # Per-reason, so /stats can show what the strict gate is actually catching.
        db.bump(item["tg_id"], f"rej:{reason}")
        if reason in llm.DROP_REASONS:
            # Not IT work for hire: self-promo, ads, digests, bait, non-dev roles.
            # Counted, not delivered — nobody wants these in either feed.
            return
    payload.setdefault("client", None)
    payload["client"] = payload.get("client") or item.get("sender")
    await _publish(payload, item["link"], item["tg_id"])


async def _next_batch() -> list[dict]:
    """One item minimum, then whatever else shows up within classify_wait."""
    batch = [await reader.queue.get()]
    deadline = asyncio.get_running_loop().time() + cfg.classify_wait
    while len(batch) < cfg.classify_batch:
        timeout = deadline - asyncio.get_running_loop().time()
        if timeout <= 0:
            break
        try:
            batch.append(await asyncio.wait_for(reader.queue.get(), timeout))
        except TimeoutError:
            break
    return batch


async def run() -> None:
    while True:
        try:
            batch = await _next_batch()
            # A batch deliberately spans chats, so the cheap model is billed per
            # request but counted per message — that is the only per-chat number
            # that means anything here.
            db.bump_many("cheap", Counter(i["tg_id"] for i in batch))
            mask = await llm.classify([i["text"] for i in batch])
            hits = [item for item, keep in zip(batch, mask, strict=True) if keep]
            db.bump_many("passed", Counter(i["tg_id"] for i in hits))
            log.info("stage-1: %d/%d passed", len(hits), len(batch))
            for item in hits:
                asyncio.create_task(_handle(item))
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("pipeline iteration failed")
            await asyncio.sleep(2)
