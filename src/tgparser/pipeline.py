"""Queue consumer: batch classify -> parse -> dedup -> draft -> notify.

Stage 2 tiers what it parses: tier A is a clean order and goes everywhere, tier B
is doubtful and goes to private chats only. Anything rejected for a reason in
llm.DROP_REASONS is not delivered at all.

Dedup runs twice, on purpose. The exact hash of the message is checked *before*
the expensive model, because the repost that used to slip through is a message
its author deleted and posted again unchanged — same words, new id, new link.
The fuzzy fingerprint of the parsed order is checked after, for the reposts that
were reworded on the way.
"""

import asyncio
import hashlib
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
_WORD = re.compile(r"\w+", re.UNICODE)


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


def fingerprint(text: str) -> str:
    """Hash of the message as posted, not of what the model made of it.

    This is the one the deleted-and-reposted case needs: the text comes back
    word for word under a new message id, so `seen` does not recognise it and
    the parsed fields are re-derived from scratch. Only word characters are
    hashed, so an added emoji, a swapped dash or re-flowed whitespace still
    lands on the same value.
    """
    words = " ".join(_WORD.findall(text.lower()))
    return hashlib.blake2s(words.encode(), digest_size=16).hexdigest() if words else ""


# Characters of a word kept for the overlap prefilter. Enough to tell two words
# apart, short enough that a Russian case ending does not make one word into two:
# "магазина" and "магазину" have to land on the same token.
_STEM = 5


def shingles(norm: str) -> frozenset[str]:
    """Stemmed word set of a fingerprint — the cheap half of the fuzzy match."""
    return frozenset(word[:_STEM] for word in norm.split() if len(word) > 3)


def overlap(a: frozenset[str], b: frozenset[str]) -> float:
    """Containment rather than Jaccard: a repost that drops half the description
    is still the same order, and containment does not punish it for being short."""
    return len(a & b) / min(len(a), len(b)) if a and b else 0.0


def client_key(client: str | None) -> str | None:
    """`@Name`, `Name ` and `name` are one person as far as dedup is concerned."""
    who = str(client or "").strip().lstrip("@").lower()
    return who or None


def find_duplicate(norm: str, text_hash: str = "", client: str | None = None) -> int | None:
    """The order this one repeats, or None.

    Cheapest signal first:
      1. the message hash — an exact repost, whatever the parse made of it;
      2. stemmed word overlap, which is what actually rejects an unrelated order.
         SequenceMatcher's own quick_ratio cannot: it compares character counts,
         and two unrelated Russian texts of similar length score around 0.7 on
         that alone. Word overlap puts them under 0.3 and a real repost over 0.5;
      3. the character ratio, at a lower bar when both orders name the same
         client. One person reposting their own task, reworded, is the common
         repost — between two chats the text is usually copy-pasted instead.

    ponytail: still a linear scan, now over a day's orders rather than half an
    hour's, capped by DEDUP_SCAN. Swap in embeddings + a vector index only if the
    window has to grow past that.
    """
    if text_hash and (hit := db.order_by_hash(text_hash, cfg.dedup_window)) is not None:
        return hit
    who = client_key(client)
    marks = shingles(norm)
    # b is what SequenceMatcher indexes; set_seq1 per row reuses that index.
    matcher = SequenceMatcher(None, b=norm)
    for row in db.recent_orders(cfg.dedup_window, cfg.dedup_scan):
        if overlap(marks, shingles(row["norm"])) < cfg.dedup_overlap:
            continue
        floor = cfg.dedup_ratio_client if who and who == row["client"] else cfg.dedup_ratio
        matcher.set_seq1(row["norm"])
        if matcher.real_quick_ratio() < floor:
            continue
        if matcher.ratio() >= floor:
            return int(row["id"])
    return None


def _fold(existing: int, item: dict) -> list[str] | None:
    """Add this message to the order it repeats. Caller holds the publish lock."""
    links = db.append_link(existing, item["link"])
    db.bump(item["tg_id"], "dupes")
    return links


async def _show_links(order_id: int, links: list[str] | None) -> None:
    """Rewrite the card that was already sent so it lists the new link too.

    Worth doing even when the repost is verbatim: the original is often deleted
    by then, and the card would otherwise point at a dead message.
    """
    if not links:
        return
    row = db.get_order(order_id)
    if row:
        await bot.refresh(order_id, json.loads(row["payload"]), links)


async def _collapse(item: dict) -> bool:
    """Fold a verbatim repost into its original before stage 2 is billed for it."""
    async with _publish_lock:
        existing = db.order_by_hash(item["hash"], cfg.dedup_window)
        links = _fold(existing, item) if existing is not None else None
    if existing is None:
        return False
    log.info("exact repost of order %s, skipping stage 2", existing)
    await _show_links(existing, links)
    return True


async def _publish(payload: dict, item: dict) -> None:
    norm = normalize(payload)
    if not norm:
        return
    async with _publish_lock:
        existing = find_duplicate(norm, item["hash"], payload.get("client"))
        if existing is not None:
            links = _fold(existing, item)
        else:
            order_id = db.insert_order(
                norm, payload, [item["link"]], item["hash"], client_key(payload.get("client"))
            )
            db.bump(item["tg_id"], "orders" if payload.get("tier") == "a" else "maybe")
    if existing is not None:
        await _show_links(existing, links)
        return
    # Outside the lock: drafting is another round trip to the provider, and the
    # lock is only there to stop two copies of one order being inserted at once.
    if payload.get("tier", "a") in cfg.reply_tiers:
        if draft := await llm.draft_reply(payload, item["text"]):
            payload["reply"] = draft
            db.update_payload(order_id, payload)
            db.bump(item["tg_id"], "replies")
    await bot.deliver(order_id, payload, [item["link"]])


async def _handle(item: dict) -> None:
    item["hash"] = fingerprint(item["text"])
    if await _collapse(item):
        return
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
    await _publish(payload, item)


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
