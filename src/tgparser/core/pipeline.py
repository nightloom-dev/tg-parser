"""Queue consumer: batch classify -> parse -> dedup -> score + draft -> notify.

Stage 2 tiers what it parses: tier A is a clean order and goes everywhere, tier B
is doubtful and goes to private chats only. Anything rejected for a reason in
llm.DROP_REASONS is not delivered at all.

Dedup runs twice, on purpose. The exact hash of the message is checked *before*
the expensive model, because the repost that used to slip through is a message
its author deleted and posted again unchanged — same words, new id, new link.
The fuzzy fingerprint of the parsed order is checked after, for the reposts that
were reworded on the way.

Everything here works on `Post`, so a source is only ever a string in a counter.
"""

import asyncio
import json
import logging
from collections import Counter

from . import dedup, llm, notify, store
from .config import cfg
from .models import Post

log = logging.getLogger(__name__)

_parse_slots = asyncio.Semaphore(5)
_publish_lock = asyncio.Lock()

# Bounded on purpose: a source that floods has to wait on the pipeline rather
# than grow the process until it is killed. Sources push through `sink`.
queue: asyncio.Queue[Post] = asyncio.Queue(maxsize=2000)


async def sink(post: Post) -> bool:
    """Take one normalised post from a source. False if it is old news.

    This is the whole contract a source adapter has with the core, and the one
    place the claim ledger is written: dedup by (source, external_id) is the
    core's job, so a new platform cannot get it subtly wrong.
    """
    if not store.claim(post.source, post.external_id):
        return False
    store.bump(post.source, "seen")
    await queue.put(post)
    return True


def _fold(existing: int, post: Post) -> list[str] | None:
    """Add this message to the order it repeats. Caller holds the publish lock."""
    links = store.append_link(existing, post.url)
    store.bump(post.source, "dupes")
    return links


async def _show_links(order_id: int, links: list[str] | None) -> None:
    """Rewrite the card that was already sent so it lists the new link too.

    Worth doing even when the repost is verbatim: the original is often deleted
    by then, and the card would otherwise point at a dead message.
    """
    if not links:
        return
    row = store.get_order(order_id)
    if row:
        await notify.refresh(order_id, json.loads(row["payload"]), links)


async def _collapse(post: Post, text_hash: str) -> bool:
    """Fold a verbatim repost into its original before stage 2 is billed for it."""
    async with _publish_lock:
        existing = store.order_by_hash(text_hash, cfg.dedup_window)
        links = _fold(existing, post) if existing is not None else None
    if existing is None:
        return False
    log.info("%s: exact repost of order %s, stage 2 skipped", post.source, existing)
    await _show_links(existing, links)
    return True


async def _publish(payload: dict, post: Post, text_hash: str) -> None:
    norm = dedup.normalize(payload)
    if not norm:
        # Stage 2 called this an order and filled in no role, stack or
        # description, so dedup has nothing to fingerprint and the card would be
        # empty. Dropped — silently until now, which is how a prompt that quietly
        # stopped filling those fields would read as a feed gone quiet.
        log.warning("%s: parsed order has nothing to identify it by, dropped", post.source)
        return
    async with _publish_lock:
        existing = dedup.find_duplicate(norm, text_hash, payload.get("client"))
        if existing is not None:
            links = _fold(existing, post)
        else:
            order_id = store.insert_order(
                norm, payload, [post.url], text_hash, dedup.client_key(payload.get("client")),
                post.text,
            )
            store.bump(post.source, "orders" if payload.get("tier") == "a" else "maybe")
    if existing is not None:
        log.info("%s: repeats order %s, %d link(s) on it now",
                 post.source, existing, len(links or []))
        await _show_links(existing, links)
        return
    log.info("order %s from %s · tier %s · %s", order_id, post.source,
             payload.get("tier", "a"), str(payload.get("role") or "?")[:60])
    # Outside the lock: the score and the draft are round trips to the provider,
    # and the lock is only there to stop two copies of one order being inserted
    # at once. Neither needs the other, so they run side by side and the card
    # waits for the slower of the two, not for both in a row.
    tier = payload.get("tier", "a")
    score, draft = await asyncio.gather(
        llm.score_order(payload, post.text, post.created_at)
        if tier in cfg.score_tiers else _nothing(),
        llm.draft_reply(payload, post.text) if tier in cfg.reply_tiers else _nothing(),
        return_exceptions=True,
    )
    # Both promise never to raise. One that breaks the promise anyway costs its
    # own half and never the card: the order is already stored and counted, so
    # a card that is not sent now is an order lost for good — and every repost
    # of it would be folded into that card nobody ever saw.
    for what, result in (("score", score), ("draft", draft)):
        if isinstance(result, BaseException):
            log.error("order %s: %s failed", order_id, what, exc_info=result)
    score = None if isinstance(score, BaseException) else score
    draft = None if isinstance(draft, BaseException) else draft
    if score:
        payload["score"] = score
    if draft:
        payload["reply"] = draft
        store.bump(post.source, "replies")
    if score or draft:
        store.update_payload(order_id, payload)
    # Reposts folded in while those two were on their way already tried to
    # refresh a card that did not exist yet: send it with every link it has by
    # now, not only the one it started with.
    row = store.get_order(order_id)
    await notify.deliver(order_id, payload, json.loads(row["links"]) if row else [post.url])


async def _nothing() -> None:
    """The half of the gather above that a tier is not configured for."""
    return None


async def _handle(post: Post) -> None:
    text_hash = dedup.fingerprint(post.text)
    if await _collapse(post, text_hash):
        return
    async with _parse_slots:
        store.bump(post.source, "smart")
        payload = await llm.parse(post.context, post.text)
    if payload is None:
        # Not an offer of work at all. Counted, because a source that produces
        # nothing but these is the source worth removing.
        store.bump(post.source, "dropped")
        log.info("%s: not an offer of work", post.source)
        return
    if reason := payload.get("reject"):
        # Per-reason, so /stats can show what the strict gate is actually catching.
        store.bump(post.source, f"rej:{reason}")
        if reason in llm.DROP_REASONS:
            # Not IT work for hire: self-promo, ads, digests, bait, non-dev roles.
            # Counted, not delivered — nobody wants these in either feed.
            log.info("%s: rejected as %s, not delivered", post.source, reason)
            return
    payload.setdefault("client", None)
    payload["client"] = payload.get("client") or post.author
    await _publish(payload, post, text_hash)


async def _next_batch() -> list[Post]:
    """One post minimum, then whatever else shows up within classify_wait."""
    batch = [await queue.get()]
    deadline = asyncio.get_running_loop().time() + cfg.classify_wait
    while len(batch) < cfg.classify_batch:
        timeout = deadline - asyncio.get_running_loop().time()
        if timeout <= 0:
            break
        try:
            batch.append(await asyncio.wait_for(queue.get(), timeout))
        except TimeoutError:
            break
    return batch


async def run() -> None:
    while True:
        try:
            batch = await _next_batch()
            # A batch deliberately spans sources, so the cheap model is billed
            # per request but counted per message — that is the only per-source
            # number that means anything here.
            store.bump_many("cheap", Counter(p.source for p in batch))
            mask = await llm.classify([p.text for p in batch])
            hits = [post for post, keep in zip(batch, mask, strict=True) if keep]
            store.bump_many("passed", Counter(p.source for p in hits))
            # The queue depth rides along rather than getting a line of its
            # own: `sink` blocks on a full queue, and a source held up by the
            # pipeline is otherwise indistinguishable from a quiet one.
            log.info("stage-1: %d/%d passed, queue %d", len(hits), len(batch), queue.qsize())
            for post in hits:
                asyncio.create_task(_handle(post))
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("pipeline iteration failed")
            await asyncio.sleep(2)
