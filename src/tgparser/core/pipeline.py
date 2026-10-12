"""Queue consumer: batch classify -> parse -> dedup -> score + draft -> notify.

Stage 2 tiers what it parses: tier A is a clean order and goes everywhere, tier B
is doubtful and goes to private chats only, tier V is a staff vacancy and goes to
the topics bound for vacancies only. Anything rejected for a reason in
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
import contextvars
import dataclasses
import json
import logging
import re
import time
import weakref
from collections import Counter

from . import dedup, llm, notify, store
from .config import cfg
from .models import Post

log = logging.getLogger(__name__)

_parse_slots = asyncio.Semaphore(5)
_publish_lock = asyncio.Lock()
# One task sends an order's card at a time. A better copy that takes an order
# over (_better) finishes the card while the first copy may still be finishing
# it, and two sends side by side would each find no chat that has it yet.
_sending: weakref.WeakValueDictionary[int, asyncio.Lock] = weakref.WeakValueDictionary()

# The `pending` row of the post the current task is working on, so the order it
# becomes can be written against it (store.insert_order) without threading an
# id through every function between. None outside the pipeline's own tasks.
_current: contextvars.ContextVar[int | None] = contextvars.ContextVar("pending", default=None)
# Set by `sink`, so a quiet pipeline wakes up for a new post instead of polling
# the table. Made by run(), inside the loop it belongs to.
_arrived: asyncio.Event | None = None
# Set when a post is set aside or passed through, so the dispatcher looks at
# the clock again. Made by run(), like `_arrived`.
_wake: asyncio.Event | None = None
# Rows past stage 1 that a task is working on right now. In memory on purpose:
# after a restart nothing is, and every row left is picked up again.
_running: set[int] = set()
# The tasks themselves. The loop keeps only a weak reference to a task, so one
# nobody holds can be collected mid-run — and its row would then sit in
# `_running` until the next restart, never dispatched again.
_tasks: set[asyncio.Task] = set()
# For each row that has been tried: how many answers its model had given at
# its last failed try (or when it was first taken). A row that fails again
# after that number moved failed while the model answered others.
_marks: dict[int, int] = {}

# Strikes — failures while the model answered others — before a post is taken
# to be the problem itself: stage 1 then passes it through, like any batch it
# cannot read, and stage 2 counts it `unparsed` and tries it only rarely.
STRIKES = 3
# How often a post stage 2 has struck out on is still tried. Not never: on a
# bad day a provider fails at random, and a post that was only unlucky is
# read on one of these, until the retention sweep gives it up after a week.
STRUCK_OUT_EVERY = 6 * 3600


# What a new order is counted as in `stats`, by its tier.
TIER_COUNTERS = {"a": "orders", "b": "maybe", "v": "vacancies"}


class NoVerdict(Exception):
    """Stage 2 could not be had for this post, this time."""

_POST_FIELDS = frozenset(f.name for f in dataclasses.fields(Post))


def _dump(post: Post) -> str:
    # `raw` is whatever the platform handed over; anything in it that JSON has
    # no word for is kept as its repr rather than costing the post.
    return json.dumps(dataclasses.asdict(post), ensure_ascii=False, default=str)


def _load(raw: str) -> Post:
    data = {k: v for k, v in json.loads(raw).items() if k in _POST_FIELDS}
    data["context"] = tuple(data.get("context") or ())
    return Post(**data)


def _lean(post: Post) -> str:
    """The post as the journal keeps it: without `raw`, which is the platform's
    whole payload again — a Hacker News hit carries the comment twice over —
    and without the context, which is up to seven more messages, each a row
    of its own already. Stage 1 never reads it; the context stage 2 was shown
    goes into its half of the row (see _handle)."""
    data = dataclasses.asdict(post)
    data.pop("raw", None)
    data.pop("context", None)
    return json.dumps(data, ensure_ascii=False, default=str)


def _journal(post: Post, outcome: str | None, **fields) -> None:
    """What became of `post`, to the journal (store.journal). Bookkeeping: a
    write the database will not take is logged and costs the post nothing."""
    try:
        store.journal(post.source, post.external_id, outcome, post_if_new=_lean(post), **fields)
    except Exception:
        log.warning("journal: could not record %s for %s/%s", outcome or "a try",
                    post.source, post.external_id, exc_info=True)


def skipped(post: Post, reason: str, note: str | None = None) -> None:
    """A post a source turned away before the queue — a message with no text,
    a letter whose subject reads as self-promotion, a post too old to be new.

    The other half of `sink` for the journal: what never reached the models is
    exactly what nobody would otherwise know was lost. Never raises.
    """
    try:
        store.journal_skip(post.source, post.external_id, _lean(post), reason, note)
    except Exception:
        log.warning("journal: could not record %s/%s as skipped", post.source,
                    post.external_id, exc_info=True)


# Why a staff vacancy from a post that is only a title is not delivered: the
# reason it is rejected with, in the journal and in /stats.
TITLE_ONLY = "title_only"


def stage_2_outcome(payload: dict | None, title_only: bool = False) -> tuple[str, str | None]:
    """What stage 2's answer means for delivery: (outcome, reject reason).

    `order` goes on to dedup and a card — an answer with no title, stack or
    description too, whose card is then built from the post's own text
    (_from_text); `not_order` and `rejected` end there. scripts/eval.py reads
    answers through this too, so what it measures is what the bot does.

    A staff vacancy from a post that is only a title (Post.title_only) is
    rejected as TITLE_ONLY. Such a card says who hires and for what role, and
    nothing of the work: from 5 to 10 October, LinkedIn's first days, that
    was 211 of the 217 cards its alerts made, a digest's six at a time, and
    the description stage 2 wrote for one was the title again or a guess. A
    contract or freelance title still makes a card: the title itself says
    there is paid work, and there are few of them.
    """
    if payload is None:
        return "not_order", None
    reason = payload.get("reject")
    if reason in llm.DROP_REASONS:
        return "rejected", reason
    if title_only and reason == "vacancy":
        return "rejected", TITLE_ONLY
    return "order", reason


# The journal's note on a post whose card stage 2 gave nothing to fill.
FROM_TEXT_NOTE = ("stage 2 filled in no title, stack or description:"
                  " the card is the post's own text")
# How much of the post's first line a card built from it takes as its title.
TITLE_FROM_TEXT = 100
# A letter or a digit: a line of "____" or of emoji is no title.
_WORD = re.compile(r"[^\W_]")


def _from_text(payload: dict, text: str) -> None:
    """A title and a description for an answer that has neither, out of the
    post itself: its first line with a word in it, and the whole of it.

    In the post's own language, not the Russian the prompt asks for — but a
    card in English beats no card. A LinkedIn listing's first line is the role
    and a Hacker News post's the company and the role, which is what the
    title would have said anyway."""
    line = next((s.strip() for s in text.splitlines() if _WORD.search(s)), "")
    if len(line) > TITLE_FROM_TEXT:
        # At a word, unless the last space is so early that the title would be
        # a word or two of a long line.
        cut = line[:TITLE_FROM_TEXT]
        space = cut.rfind(" ")
        line = (cut[:space] if space > TITLE_FROM_TEXT // 2 else cut).rstrip() + "…"
    payload["title"] = line or ("Вакансия" if payload.get("tier") == "v" else "Заказ")
    payload["description"] = text.strip()
    payload["from_text"] = True


def _noted(payload: dict) -> dict:
    """The journal's note for an order whose card _from_text made. Written with
    every outcome, since a failed send writes its error over the note."""
    return {"note": FROM_TEXT_NOTE} if payload.get("from_text") else {}


async def sink(post: Post) -> bool:
    """Take one normalised post from a source. False if it is old news.

    This is the whole contract a source adapter has with the core, and the one
    place the claim ledger is written: dedup by (source, external_id) is the
    core's job, so a new platform cannot get it subtly wrong. The claim and the
    queued row are written together, so a post that was claimed is a post that
    will be read — and a source never waits on the models to hand one over.

    A post by a blocked author is claimed and never queued: the models are not
    billed for a bot, and the same post is not offered again.
    """
    if store.blocked(post.author_key) is not None:
        return _blocked(post)
    if not store.admit(post.source, post.external_id, _dump(post)):
        return False
    _open(post)
    store.bump(post.source, "seen")
    if _arrived is not None:
        _arrived.set()
    return True


def _blocked(post: Post) -> bool:
    """A post whose author somebody blocked, at the door. True when it was new
    to the ledger: to a source paging back for what it has not read, it is a
    post read, not one it had before."""
    if not store.claim(post.source, post.external_id):
        return False
    _drop_blocked(post)
    return True


def _drop_blocked(post: Post) -> None:
    """Counted and journalled the same way wherever the block caught it."""
    store.bump(post.source, "blocked")
    _journal(post, "blocked", note=post.author_key)
    log.info("%s: %s is blocked, not read", post.source, post.author_key)


def _is_blocked(post: Post) -> bool:
    """Asked again at every step that costs something: a block can land while a
    post waits for its turn at stage 2 or for the answer — a bot's burst of
    copies, all past stage 1 together, is exactly when one does."""
    if store.blocked(post.author_key) is None:
        return False
    _drop_blocked(post)
    return True


def enqueue(post: Post) -> None:
    """Queue a post without claiming it. For scripts/replay.py only."""
    store.enqueue(post.source, post.external_id, _dump(post))
    _open(post)
    if _arrived is not None:
        _arrived.set()


def _open(post: Post) -> None:
    """The journal row of a post that has just been queued."""
    try:
        store.journal_open(post.source, post.external_id, _lean(post))
    except Exception:
        log.warning("journal: could not open a row for %s/%s", post.source,
                    post.external_id, exc_info=True)


def waiting() -> int:
    """Posts queued and not yet read by stage 1 — the depth the log shows."""
    return store.pending_count(stage=0)


def _fold(existing: int, post: Post) -> list[str] | None:
    """Add this message to the order it repeats. Caller holds the publish lock."""
    links = store.append_link(existing, post.url)
    if links is not None:
        # None is a link the order already has: the same message read twice,
        # not a repost of it.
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
    if not row:
        return
    try:
        await notify.refresh(order_id, json.loads(row["payload"]), links)
    except asyncio.CancelledError:
        raise
    except Exception:
        # The link is stored and the post has its verdict: it is a repost.
        # Trying the whole post again would find the link already there and
        # skip this edit anyway — after billing stage 2 again for a reworded
        # one. So the edit is given up here and said so; /last draws the card
        # with every link it has.
        log.exception("order %s: its card could not be rewritten with the new link", order_id)


async def _collapse(post: Post, text_hash: str) -> bool:
    """Fold a verbatim repost into its original before stage 2 is billed for it.

    Into an order only, never a vacancy: the same words posted elsewhere, with
    other context around them, may read as an order this time, and folded into
    the vacancy's card it would never reach the orders' feed. A vacancy repost
    costs one stage-2 read and is folded after it (dedup.match)."""
    async with _publish_lock:
        existing = dedup.by_hash(text_hash, False, post.text, post.author_key, post.source)
        links = _fold(existing, post) if existing is not None else None
    if existing is None:
        return False
    _journal(post, "dup", order_id=existing,
             dup={"order": existing, "how": "hash", "ratio": 1.0, "before_stage_2": True})
    log.info("%s: exact repost of order %s, stage 2 skipped", post.source, existing)
    await _show_links(existing, links)
    return True


async def _publish(payload: dict, post: Post, text_hash: str) -> None:
    norm = dedup.normalize(payload)
    if not norm:
        # Stage 2 called this an order or a vacancy and filled in no title,
        # stack or description, so dedup had nothing to fingerprint and the
        # card nothing to say. Dropping it lost a week's worth of vacancies
        # that were only a title, a company and a place: the post's own words
        # make the card instead. Counted `empty` and noted in the journal, so a
        # prompt that quietly stops filling those fields shows in /stats.
        #
        # `norm` stays empty: such a card is matched by the hash of its text
        # alone, and leaves nothing for the fuzzy pass to match others against.
        # Three lines of a LinkedIn listing are mostly the role, and two
        # employers hiring for one role read to that pass as one repost.
        _from_text(payload, post.text)
        log.warning("%s: stage 2 filled in nothing for %s, its card is the post's text",
                    post.source, post.url)
    if post.title_only:
        # A listing of only a title, a company and a place. What stage 2 wrote
        # as its description is the title again or a guess, and the score and
        # the draft would take the guess for the task: they read the listing's
        # own lines instead, and the card quotes them and says the task is
        # behind the link.
        # Folded by the hash of its text alone, like a card made of the text:
        # two employers hiring for one role read to the fuzzy pass as one
        # repost, and the source folds a role across its letters already.
        payload["description"] = post.text
        norm = ""
    taken = None
    async with _publish_lock:
        found = dedup.match(norm, text_hash, payload.get("client"), payload.get("tier") == "v",
                            text=post.text, author=post.author_key, feed=post.source,
                            stack=payload.get("stack"))
        existing = found[0] if found else None
        if found is not None:
            links = _fold(existing, post)
            if links is not None and norm and _better(found[1], existing, payload, post):
                # Its score and draft were the worse copy's, if it had any.
                taken = {k: v for k, v in payload.items() if k not in ("score", "reply")}
                store.take_over(existing, norm, taken, text_hash,
                                dedup.client_key(payload.get("client")), post.text,
                                pending_id=_current.get())
        else:
            order_id = store.insert_order(
                norm, payload, [post.url], text_hash, dedup.client_key(payload.get("client")),
                post.text, pending_id=_current.get(),
            )
            store.bump(post.source, TIER_COUNTERS.get(str(payload.get("tier")), "maybe"))
        # After the order or the fold, not before: a crash in between reads the
        # post again from stage 2. A link the order has already is the same
        # message read twice, and was counted the first time.
        if payload.get("from_text") and (found is None or links is not None):
            store.bump(post.source, "empty")
    if found is not None:
        _journal(post, "dup", order_id=existing,
                 dup={"order": existing, "how": found[1], "ratio": found[2],
                      **({"took_over": True} if taken else {})}, **_noted(payload))
        log.info("%s: repeats order %s, %d link(s) on it now%s", post.source, existing,
                 len(links or []), ", its card is this post's now" if taken else "")
        if taken:
            # The card is this post's now: its score and draft, and wherever
            # its tier goes that the worse copy's did not. Then the copies
            # already out are drawn again from it.
            await _complete(existing, taken, post)
        await _show_links(existing, links)
        return
    _journal(post, "order", order_id=order_id, reason=payload.get("reject"), **_noted(payload))
    log.info("order %s from %s · tier %s · %s", order_id, post.source,
             payload.get("tier", "a"), str(payload.get("title") or payload.get("role") or "?")[:60])
    await _complete(order_id, payload, post)


_RANK = {"b": 1, "a": 2}


def _better(how: str, order_id: int, payload: dict, post: Post) -> bool:
    """Whether the post folded into an order makes a better card than the one
    it has: the Reddit post with a body, for the card its bare crosspost made
    (in most pairs the crosspost arrives first), or a clean copy of an order
    whose first copy was doubtful and went to private chats alone. Without
    this, the fold leaves the worse card and drops the better one."""
    row = store.get_order(order_id)
    if row is None:
        return False
    mine = str(payload.get("tier") or "a")
    theirs = str(json.loads(row["payload"]).get("tier") or "a")
    if dedup.bare(post.text) != dedup.bare(row["text"] or ""):
        # A title never draws the card of a post with a body, however stage 2
        # read the two; the post draws its crosspost's, unless stage 2 doubted
        # the post and not the title.
        return how == "title" and not dedup.bare(post.text) and not (
            mine == "b" and theirs != "b")
    return _RANK.get(mine, 0) > _RANK.get(theirs, 2)


async def _complete(order_id: int, payload: dict, post: Post) -> None:
    """The score, the draft and the card for an order already stored.

    Also what a restart runs for an order whose card it interrupted, so a half
    that is already in the payload is not asked for again.
    """
    # Outside the lock: the score and the draft are round trips to the provider,
    # and the lock is only there to stop two copies of one order being inserted
    # at once. Neither needs the other, so they run side by side and the card
    # waits for the slower of the two, not for both in a row.
    tier = payload.get("tier", "a")
    asks = {"score": tier in cfg.score_tiers and "score" not in payload,
            "reply": tier in cfg.reply_tiers and "reply" not in payload}
    score, draft = await asyncio.gather(
        _answered(llm.score_order(payload, post.text, post.created_at))
        if asks["score"] else _nothing(),
        _answered(llm.draft_reply(payload, post.text)) if asks["reply"] else _nothing(),
        return_exceptions=True,
    )
    # Both promise never to raise. One that breaks the promise anyway costs its
    # own half and never the card: the order is already stored and counted, so
    # a card that is not sent now is an order lost for good — and every repost
    # of it would be folded into that card nobody ever saw.
    for what, result in (("score", score), ("draft", draft)):
        if isinstance(result, BaseException):
            log.error("order %s: %s failed", order_id, what, exc_info=result)
    (score, scored), (draft, drafted) = (
        (None, None) if isinstance(r, BaseException) or r is None else r for r in (score, draft))
    # Whoever answered and under which prompt, the answer as given: a score
    # nobody can trace back to a model is a score nobody can test.
    if asks["score"]:
        _journal(post, None, score={**_by(scored), "answer": (scored or {}).get("data"),
                                    "result": score})
    if asks["reply"]:
        _journal(post, None, reply={**_by(drafted), "text": draft})
    if score:
        payload["score"] = score
    if draft:
        payload["reply"] = draft
        store.bump(post.source, "replies")
    if score or draft:
        store.update_payload(order_id, payload, text=post.text)
    # Reposts folded in while those two were on their way already tried to
    # refresh a card that did not exist yet: send it with every link it has by
    # now, not only the one it started with. And as the store has it: a better
    # copy may have taken the order over meanwhile (_better), and then the card
    # is that copy's, with the score and the draft it is getting.
    async with _sending.setdefault(order_id, asyncio.Lock()):
        row = store.get_order(order_id)
        if row:
            payload = json.loads(row["payload"])
        await notify.deliver(order_id, payload, json.loads(row["links"]) if row else [post.url])
    _carded(post, order_id)


async def _nothing() -> None:
    """The half of the gather above that a tier is not configured for."""
    return None


async def _answered(call) -> tuple[object, dict | None]:
    """`call`'s result, and the llm.last_answer behind it. gather runs each
    call in a task of its own, and a context variable set there never reaches
    the caller's."""
    llm.last_answer.set(None)
    result = await call
    return result, llm.last_answer.get()


def _by(answer: dict | None) -> dict:
    return {"model": (answer or {}).get("model"), "prompt": (answer or {}).get("prompt")}


def _carded(post: Post, order_id: int) -> None:
    """Where the card went, to the journal: topics and DMs that have it. None
    of either and no DRY_RUN is a card nobody saw. Never raises."""
    try:
        chats = [r["chat_id"] for r in store.list_deliveries(order_id)]
        card = {"topics": sum(c < 0 for c in chats), "dms": sum(c > 0 for c in chats)}
        if cfg.dry_run:
            card["dry_run"] = True
    except Exception:
        log.warning("journal: could not count where order %s went", order_id, exc_info=True)
        return
    _journal(post, None, card=card)


async def _handle(post: Post) -> None:
    # Queued before its author was blocked. Before the repost check too: a
    # bot's copy must not add its link to somebody else's card.
    if _is_blocked(post):
        return
    text_hash = dedup.fingerprint(post.text)
    if await _collapse(post, text_hash):
        return
    async with _parse_slots:
        # Blocked while it waited for a slot: stage 2 is not billed for it.
        if _is_blocked(post):
            return
        llm.last_answer.set(None)
        try:
            payload = await llm.parse(post.context, post.text, post.about)
        except Exception as exc:
            # Not "not an order": that is how a night of rate limits once went
            # into "мимо". The post is set aside and tried again (_setback).
            raise NoVerdict(f"{type(exc).__name__}: {exc}") from exc
        # Once the verdict is in, not before a call that may wait out a night.
        store.bump(post.source, "smart")
    answer = llm.last_answer.get() or {}
    outcome, reason = stage_2_outcome(payload, post.title_only)
    # The whole answer, the tier and the verbatim quote included: "why did this
    # not come through" is answered here or nowhere.
    _journal(post, outcome if outcome != "order" else None, reason=reason,
             stage2={"model": answer.get("model"), "prompt": llm.PROMPTS["parse"],
                     "context": list(llm.shown(post.context)),
                     "answer": answer.get("data", payload)})
    if payload is None:
        # Not an offer of work at all. Counted, because a source that produces
        # nothing but these is the source worth removing.
        store.bump(post.source, "dropped")
        log.info("%s: not an offer of work", post.source)
        return
    if reason:
        if outcome != "order" or reason != "vacancy":
            # Per-reason, so /stats can show what the strict gate is actually
            # catching. A vacancy on its way to its own feed is no catch: it is
            # counted `vacancies` once it turns out to be new.
            store.bump(post.source, f"rej:{reason}")
        if outcome == "rejected":
            # Not work we take: self-promo, ads, digests, bait, non-dev roles,
            # staff vacancies with nothing but a title. Counted, not delivered
            # — nobody wants these in either feed.
            log.info("%s: rejected as %s, not delivered", post.source, reason)
            return
    payload.setdefault("client", None)
    payload["client"] = payload.get("client") or post.author
    # For the card's footer: which feed, and when the client posted — which is
    # not when the card arrives, for a feed read late or with a lag.
    payload["source"] = post.source
    payload["posted_at"] = post.created_at
    # A contract that is only a title: its card says the task is behind the
    # link, rather than show a description stage 2 could only have guessed.
    # Ours to write, never the answer's: it decides what the card hides.
    payload.pop("title_only", None)
    if post.title_only:
        payload["title_only"] = True
    # Whom the card's «Блок» blocks: the post's author, whoever `client` names.
    # Stage 2 may have read a contact out of the text, and a bot advertises
    # somebody else's handle as often as its own. Always written over: an
    # answer that brings an `author` of its own must not choose whom an
    # admin's tap blocks.
    payload.pop("author", None)
    if post.author_key:
        payload["author"] = {"key": post.author_key, "name": post.author or post.author_id}
    # Blocked while stage 2 was reading it: no card, and no link on anybody's.
    if _is_blocked(post):
        return
    await _publish(payload, post, text_hash)


async def _process(pending_id: int, post: Post, order_id: int | None = None) -> None:
    """Everything after stage 1 for one post, then off the queue.

    Off the queue only with a verdict, or with its card sent. Anything short of
    that sets it aside for another try (_setback) — a stage 2 with no answer,
    a card Telegram would not take. A shutdown leaves the row where it is, and
    the next start picks it up at stage 2, or at its card if it had become an
    order by then.
    """
    _current.set(pending_id)
    _marks.setdefault(pending_id, llm.answered(cfg.model_smart))
    try:
        if order_id is None:
            await _handle(post)
        else:
            await _resume(order_id, post)
    except asyncio.CancelledError:
        raise
    except NoVerdict as exc:
        log.warning("%s: stage 2 gave no verdict on %s: %s", post.source, post.url, exc)
        _setback(pending_id, post, cfg.model_smart, stage=1, error=str(exc))
    except Exception as exc:
        # Past stage 2. The order is stored and the row knows it, so the next
        # try goes straight to the card, and whoever already has it is skipped.
        log.exception("%s: post %s failed after stage 2, will try again",
                      post.source, post.external_id)
        _setback(pending_id, post, None, stage=1, error=f"{type(exc).__name__}: {exc}")
    else:
        store.done([pending_id])
        _marks.pop(pending_id, None)
    finally:
        _running.discard(pending_id)


def _setback(pending_id: int, post: Post, model: str | None, stage: int,
             error: str | None = None) -> None:
    """Set a post aside after a try without a verdict, and decide what next.

    The one question is whose fault it was. If `model` has answered other posts
    since this one last failed, the post is the problem — a strike. If it has
    not, the model is down, whatever the error said, and nothing counts against
    the post: it is tried again in LLM_RETRY_MIN, doubling to LLM_RETRY_MAX, as
    long as that lasts. Its slot is free meanwhile, so five bad posts cannot
    hold stage 2 shut for everybody else.

    At STRIKES a post in stage 1 goes to stage 2 on its own; one in stage 2 is
    counted `unparsed` and from then on tried every STRUCK_OUT_EVERY.
    """
    strike = model is not None and llm.answered(model) > _marks.get(pending_id, 0)
    if model is not None:
        _marks[pending_id] = llm.answered(model)
    row = store.conn().execute(
        "SELECT fails, strikes FROM pending WHERE id = ?", (pending_id,)
    ).fetchone()
    if row is None:
        return
    fails, strikes = row["fails"] + 1, row["strikes"] + strike
    note = error[:500] if error else None
    if stage == 0 and strikes >= STRIKES:
        log.warning("%s: stage 1 keeps failing on %s alone, passing it through",
                    post.source, post.url)
        store.screened([pending_id], [])
        _journal(post, "passed", tries=fails, note=note,
                 stage1={"prompt": llm.PROMPTS["classify"], "struck_out": True})
        _marks.pop(pending_id, None)
        if _wake is not None:
            _wake.set()
        return
    delay = min(cfg.llm_retry_min * 2 ** min(fails - 1, 20), cfg.llm_retry_max)
    if stage == 1 and strikes >= STRIKES:
        delay = STRUCK_OUT_EVERY
        if strikes == STRIKES and strike:
            store.bump(post.source, "unparsed")
            log.error("%s: no verdict on %s after %d tries while the model answered others;"
                      " trying it again every %dh", post.source, post.url, fails,
                      STRUCK_OUT_EVERY // 3600)
    store.set_aside(pending_id, time.time() + delay, strike)
    # `unparsed` only on stage 2's own strike-out: a card Telegram would not
    # take, after the order is stored, is still the order it is.
    _journal(post, "unparsed" if stage == 1 and strike and strikes >= STRIKES else None,
             tries=fails, note=note)
    if _wake is not None:
        _wake.set()


async def _resume(order_id: int, post: Post) -> None:
    """Finish the card of an order whose card did not go out — a restart, or
    Telegram — before the post leaves the queue."""
    row = store.get_order(order_id)
    if row is None:
        log.warning("order %s is gone, its card cannot be finished", order_id)
        _journal(post, "gave_up", order_id=order_id,
                 note=f"order {order_id} was gone before its card went out")
        return
    payload = json.loads(row["payload"])
    # Said again here: the post may have been queued before the journal, or
    # stopped between its order and the line that records it.
    _journal(post, "order", order_id=order_id, **_noted(payload))
    if store.list_deliveries(order_id):
        # Some chats have the card already, as it was: the rest get the same
        # one, without asking for a score or a draft it never had.
        async with _sending.setdefault(order_id, asyncio.Lock()):
            row = store.get_order(order_id) or row
            await notify.deliver(order_id, json.loads(row["payload"]), json.loads(row["links"]))
        # Those that have it may have a worse copy's card: a better one took the
        # order over and failed on its own card before it drew theirs again.
        await _show_links(order_id, json.loads(row["links"]))
        _carded(post, order_id)
        return
    log.info("order %s: finishing a card that did not go out", order_id)
    await _complete(order_id, payload, post)


async def _dispatcher() -> None:
    """Starts the posts past stage 1 as they come due — set aside after a try,
    passed through by stage 1, or left by the last stop.

    A task of its own, next to the consumer: the consumer can spend hours
    waiting out the stage-1 model's limit, and a post waiting for stage 2 or
    for its card has no business waiting on that model.
    """
    assert _wake is not None, "run() makes the event"
    while True:
        try:
            _dispatch()
            due = store.next_due(stage=1)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("dispatch failed")
            due = int(time.time()) + 2
        _wake.clear()
        # A hair past it, so the post is due for sure when the query runs.
        timeout = None if due is None else max(0.0, due - time.time()) + 0.01
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(_wake.wait(), timeout)


def _dispatch() -> None:
    """A task for every post past stage 1 that is due and has none."""
    for row in store.due_past_stage_1(_running):
        try:
            post = _load(row["post"])
        except Exception:
            # Only a row written by some other version could do this, and
            # reading it again would fail the same way.
            log.exception("queued post %s cannot be read, dropped", row["id"])
            _unreadable(row)
            store.done([row["id"]])
            continue
        _running.add(row["id"])
        task = asyncio.create_task(_process(row["id"], post, row["order_id"]))
        _tasks.add(task)
        task.add_done_callback(_tasks.discard)


async def _next_batch() -> list[tuple[int, Post]]:
    """One post minimum, then whatever else shows up within classify_wait.

    Oldest first, among those due — which is why the wait also ends when the
    next post set aside comes due. The consumer is the only reader of stage 0
    and reads one batch at a time, so a batch still being classified cannot be
    taken twice.
    """
    assert _arrived is not None, "run() makes the event"
    loop = asyncio.get_running_loop()
    deadline = None
    while True:
        rows = store.pending(cfg.classify_batch)
        if rows and deadline is None:
            deadline = loop.time() + cfg.classify_wait
        if len(rows) >= cfg.classify_batch or (deadline is not None and loop.time() >= deadline):
            break
        # No await between the query above and this clear, so a post that
        # arrives in between cannot be missed: it sets the event after.
        _arrived.clear()
        timeout = None if deadline is None else deadline - loop.time()
        if (due := store.next_due(stage=0)) is not None:
            until = max(0.0, due - time.time()) + 0.01
            timeout = until if timeout is None else min(timeout, until)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(_arrived.wait(), timeout)
    batch = []
    for row in rows:
        try:
            batch.append((row["id"], _load(row["post"])))
        except Exception:
            log.exception("queued post %s cannot be read, dropped", row["id"])
            _unreadable(row)
            store.done([row["id"]])
    return batch


def _unreadable(row) -> None:
    try:
        store.journal(row["source"], row["external_id"], "unreadable", note=str(row["post"])[:500])
    except Exception:
        log.warning("journal: could not record queued post %s as unreadable", row["id"],
                    exc_info=True)


async def _screen(batch: list[tuple[int, Post]]) -> None:
    """Stage 1 over one batch: the misses leave the queue, the hits go on."""
    posts = [post for _, post in batch]
    for pid, _ in batch:
        _marks.setdefault(pid, llm.answered(cfg.model_cheap))
    llm.last_answer.set(None)
    try:
        mask = await llm.classify([p.text for p in posts])
    except llm.Stalled as exc:
        # The model failed like an outage, and nothing else was answered
        # meanwhile. Set aside, not held: the next batch is somebody else's.
        log.warning("stage-1 got no answer for %d post(s), set aside: %s", len(batch), exc)
        for pid, post in batch:
            _setback(pid, post, cfg.model_cheap, stage=0, error=str(exc))
        return
    hits = [(pid, post) for (pid, post), keep in zip(batch, mask, strict=True) if keep]
    # Nothing is written until stage 1 has answered, so a batch that waited out
    # an outage and a restart is simply read again. After this line it is not:
    # its hits start at stage 2 on the next start.
    store.screened((pid for pid, _ in hits),
                   (pid for (pid, _), keep in zip(batch, mask, strict=True) if not keep))
    for pid, _ in batch:
        _marks.pop(pid, None)
    # Which model, which prompt, and where in which batch: a post that only
    # ever loses at the end of a full batch is a finding about the batch.
    answer = llm.last_answer.get() or {}
    said = {"model": answer.get("model"), "prompt": llm.PROMPTS["classify"],
            "batch": batch[0][0], "size": len(batch)}
    if answer.get("fallback"):
        said["fallback"] = answer["fallback"]
    for pos, ((_, post), keep) in enumerate(zip(batch, mask, strict=True)):
        _journal(post, "passed" if keep else "stage1", stage1=dict(said, pos=pos))
    if hits and _wake is not None:
        # Started by the dispatcher, like every post past stage 1.
        _wake.set()
    # A batch deliberately spans sources, so the cheap model is billed
    # per request but counted per message — that is the only per-source
    # number that means anything here.
    store.bump_many("cheap", Counter(p.source for p in posts))
    store.bump_many("passed", Counter(post.source for _, post in hits))
    # The queue depth rides along rather than getting a line of its own: a
    # backlog after an outage is otherwise indistinguishable from a quiet day.
    log.info("stage-1: %d/%d passed, queue %d", len(hits), len(batch), waiting())


async def run() -> None:
    global _arrived, _wake
    _arrived, _wake = asyncio.Event(), asyncio.Event()
    _running.clear()
    _marks.clear()
    if left := store.pending_count():
        log.info("%d post(s) still queued from before the restart, %d of them past stage 1",
                 left, left - store.pending_count(stage=0))
    dispatcher = asyncio.create_task(_dispatcher())
    try:
        while True:
            try:
                batch = await _next_batch()
                if batch:
                    await _screen(batch)
            except asyncio.CancelledError:
                raise
            except Exception:
                # The batch is still in the table at stage 0, so nothing is
                # lost: the next round reads it again.
                log.exception("pipeline iteration failed")
                await asyncio.sleep(2)
    finally:
        dispatcher.cancel()
