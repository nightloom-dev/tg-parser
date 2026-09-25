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

The queue is a table, `pending`, not memory. A post is claimed the moment it
arrives, and from then on that row is the only copy of it: it leaves the table
when the pipeline has a verdict on it and not before. A provider that is down
for the night holds the pipeline up (see llm._request) and the posts pile up
there; a restart finds them there and reads them first.
"""

import asyncio
import contextlib
import dataclasses
import json
import logging
from collections import Counter

from . import dedup, llm, notify, store
from .config import cfg
from .models import Post

log = logging.getLogger(__name__)

_parse_slots = asyncio.Semaphore(5)
_publish_lock = asyncio.Lock()

# Rows of `pending` the pipeline has taken and not finished with, by id: the
# batch at stage 1, and every post past it whose verdict is still on its way.
# In memory on purpose — after a restart nothing is in flight, so every row
# left in the table is read again.
_taken: set[int] = set()
# Set by `sink`, so a quiet pipeline wakes up for a new post instead of polling
# the table. Made by run(), inside the loop it belongs to.
_arrived: asyncio.Event | None = None

_POST_FIELDS = frozenset(f.name for f in dataclasses.fields(Post))


def _dump(post: Post) -> str:
    # `raw` is whatever the platform handed over; anything in it that JSON has
    # no word for is kept as its repr rather than costing the post.
    return json.dumps(dataclasses.asdict(post), ensure_ascii=False, default=str)


def _load(raw: str) -> Post:
    data = {k: v for k, v in json.loads(raw).items() if k in _POST_FIELDS}
    data["context"] = tuple(data.get("context") or ())
    return Post(**data)


async def sink(post: Post) -> bool:
    """Take one normalised post from a source. False if it is old news.

    This is the whole contract a source adapter has with the core, and the one
    place the claim ledger is written: dedup by (source, external_id) is the
    core's job, so a new platform cannot get it subtly wrong. The claim and the
    queued row are written together, so a post that was claimed is a post that
    will be read — and a source never waits on the models to hand one over.
    """
    if not store.admit(post.source, post.external_id, _dump(post)):
        return False
    store.bump(post.source, "seen")
    if _arrived is not None:
        _arrived.set()
    return True


def enqueue(post: Post) -> None:
    """Queue a post without claiming it. For scripts/replay.py only."""
    store.enqueue(post.source, post.external_id, _dump(post))
    if _arrived is not None:
        _arrived.set()


def waiting() -> int:
    """Posts queued and not yet at stage 1 — the depth /status and the log show."""
    return max(0, store.pending_count() - len(_taken))


def _finish(*ids: int) -> None:
    """The pipeline has its verdict on these: off the queue."""
    store.done(ids)
    _taken.difference_update(ids)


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
        try:
            payload = await llm.parse(post.context, post.text)
        except Exception:
            # No verdict: refused, or no JSON in any answer. An outage never
            # gets here — the call waits for the provider. Its own counter,
            # because "мимо" is where a failure used to hide as a non-order.
            store.bump(post.source, "unparsed")
            log.exception("%s: stage 2 gave no verdict on %s", post.source, post.url)
            return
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


async def _process(pending_id: int, post: Post) -> None:
    """Everything after stage 1 for one post, then off the queue.

    Whatever happened to it, save being cut short: a shutdown leaves the row
    where it is, and the next start reads it again from stage 1. A post that
    had already become an order by then is folded into it by its exact hash.
    """
    try:
        await _handle(post)
    except asyncio.CancelledError:
        raise
    except Exception:
        # Past stage 2, so the order is already stored, and a retry would fold
        # into it rather than send it: logged, not tried again.
        log.exception("%s: post %s failed after stage 1", post.source, post.external_id)
    _finish(pending_id)


async def _next_batch() -> list[tuple[int, Post]]:
    """One post minimum, then whatever else shows up within classify_wait.

    Oldest first, and never a post that is already on its way through.
    """
    assert _arrived is not None, "run() makes the event"
    loop = asyncio.get_running_loop()
    deadline = None
    while True:
        rows = store.pending(cfg.classify_batch, _taken)
        if rows and deadline is None:
            deadline = loop.time() + cfg.classify_wait
        if len(rows) >= cfg.classify_batch or (deadline is not None and loop.time() >= deadline):
            break
        # No await between the query above and this clear, so a post that
        # arrives in between cannot be missed: it sets the event after.
        _arrived.clear()
        timeout = None if deadline is None else deadline - loop.time()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(_arrived.wait(), timeout)
    batch = []
    for row in rows:
        try:
            batch.append((row["id"], _load(row["post"])))
        except Exception:
            # Only a row written by some other version could do this, and
            # reading it again would fail the same way.
            log.exception("queued post %s cannot be read, dropped", row["id"])
            store.done([row["id"]])
    _taken.update(pid for pid, _ in batch)
    return batch


async def _screen(batch: list[tuple[int, Post]]) -> None:
    """Stage 1 over one batch: the misses leave the queue, the hits go on."""
    posts = [post for _, post in batch]
    mask = await llm.classify([p.text for p in posts])
    # A batch deliberately spans sources, so the cheap model is billed
    # per request but counted per message — that is the only per-source
    # number that means anything here. Counted once it has answered: a batch
    # that waited out an outage and a restart is read again, not twice.
    store.bump_many("cheap", Counter(p.source for p in posts))
    hits = [(pid, post) for (pid, post), keep in zip(batch, mask, strict=True) if keep]
    store.bump_many("passed", Counter(post.source for _, post in hits))
    _finish(*(pid for (pid, _), keep in zip(batch, mask, strict=True) if not keep))
    # The queue depth rides along rather than getting a line of its own: a
    # backlog after an outage is otherwise indistinguishable from a quiet day.
    log.info("stage-1: %d/%d passed, queue %d", len(hits), len(batch), waiting())
    # Last, and nothing after it: run() hands the batch back if anything above
    # raises, and that is only safe while no post of it has a task yet.
    for pid, post in hits:
        asyncio.create_task(_process(pid, post))


async def run() -> None:
    global _arrived
    _arrived = asyncio.Event()
    _taken.clear()
    if left := store.pending_count():
        log.info("%d post(s) still queued from before the restart, reading them first", left)
    while True:
        batch: list[tuple[int, Post]] = []
        try:
            batch = await _next_batch()
            if batch:
                await _screen(batch)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("pipeline iteration failed")
            # Still in the table, so nothing is lost; handed back, so the next
            # round reads it again instead of it waiting for a restart.
            _taken.difference_update(pid for pid, _ in batch)
            await asyncio.sleep(2)
