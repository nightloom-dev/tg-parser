"""Queue consumer: batch classify -> parse -> dedup -> notify.

Stage 2 tiers what it parses: tier A is a clean order, tier B is doubtful and
tier V is a vacancy, a section of its own. A and V go to the users whose
settings they match (core/match.py); B is stored and counted and sent to
nobody (UNSENT_TIERS). Anything stage 2 rejects for a reason is not stored at
all.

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
from collections import Counter

from . import bots, dedup, facts, llm, match, notify, store
from .config import cfg
from .models import Post

log = logging.getLogger(__name__)

_parse_slots = asyncio.Semaphore(5)
_publish_lock = asyncio.Lock()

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
# The day each feed's country was last looked for in its posts (_feed_country).
_learned: dict[str, str] = {}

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
# Tiers whose cards are stored, counted and drawn by /last, and sent to
# nobody: the matching's (match.UNSENT_TIERS), named here for the journal.
UNSENT_TIERS = match.UNSENT_TIERS
# The tiers a new order may be folded into, by its own. A repost folded into a
# card that reached fewer people reaches fewer people itself: a clean order
# folded into a doubtful card, which went to nobody, would be lost. A vacancy
# and an order are kept apart, since an employer hiring staff and a client
# with a task are not the same lead; a doubtful repost of a clean order adds
# its link to the card that already went out.
FOLDS_INTO = {"a": ("a",), "b": ("a", "b"), "v": ("v",)}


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
    if data.get("account") is not None:
        data["account"] = tuple(data["account"])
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


def stage_2_outcome(payload: dict | None) -> tuple[str, str | None]:
    """What stage 2's answer means for delivery: (outcome, reject reason).

    `order` goes on to dedup and a card — an order or a vacancy, an answer
    with no title, stack or description too, whose card is then built from
    the post's own text (_from_text); `not_order` and `rejected` end there.
    scripts/eval.py reads answers through this too, so what it measures is
    what the bot does.

    A vacancy from a post that is only a title, a company and a place
    (Post.title_only, a LinkedIn alert's listing) is delivered like any other
    since vacancies became a section: for someone looking for a job the link
    is the point. It used to be rejected as `title_only`, which older days'
    counters still hold.
    """
    if payload is None:
        return "not_order", None
    # Any reason, not only one of llm.REJECT_REASONS: llm.parse names one it
    # does not know llm.UNKNOWN_REASON, and an order is only an answer that
    # gives none.
    reason = payload.get("reject")
    if reason:
        return "rejected", str(reason)
    return "order", None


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

    In the post's own language, not the reader's the prompt asks for — but a
    card in the post's words beats no card. A LinkedIn listing's first line is
    the role and a Hacker News post's the company and the role, which is what
    the title would have said anyway. A post with no such line gets no title,
    and the card names it by its section, in its reader's language."""
    line = next((s.strip() for s in text.splitlines() if _WORD.search(s)), "")
    if len(line) > TITLE_FROM_TEXT:
        # At a word, unless the last space is so early that the title would be
        # a word or two of a long line.
        cut = line[:TITLE_FROM_TEXT]
        space = cut.rfind(" ")
        line = (cut[:space] if space > TITLE_FROM_TEXT // 2 else cut).rstrip() + "…"
    payload["title"] = line
    payload["description"] = text.strip()
    # The post's own words in every reader's language: an English the model
    # wrote with no Russian beside it would make the card another one for
    # them than the journal's note says.
    for key in ("title", "description"):
        payload[key + llm.ENGLISH] = None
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
    """Add this message to the order it repeats. Caller holds the publish lock.

    The link goes on the order, and nothing is edited: the users who got the
    card keep it as it is — with hundreds of copies, an edit each per repost
    would cost more of Telegram's limits than the new cards do — and a card
    that goes out from now on, or /last, lists every link. Where the repost
    came from goes on the order too, and the caller tells the bot
    (notify.reposted) once the lock is let go: a user who left out where the
    order came from may keep where this copy did."""
    links = store.append_link(existing, post.url, post.source)
    if links is not None:
        # None is a link the order already has: the same message read twice,
        # not a repost of it.
        store.bump(post.source, "dupes")
    return links


async def _collapse(post: Post, text_hash: str) -> bool:
    """Fold a verbatim repost into its original before stage 2 is billed for it.

    Into a clean order only, a card that went out: the same words posted
    elsewhere, with other context around them, may read as a clean order
    this time, and folded into a vacancy's card or a doubtful one it would
    reach the wrong people or nobody. A repost of either costs one stage-2
    read and is folded after it, by its own tier (dedup.match). So does the
    same text from another author of the platform, which is another post
    when its contact is whoever wrote it."""
    async with _publish_lock:
        existing = store.order_by_hash(text_hash, cfg.dedup_hash_window, FOLDS_INTO["a"],
                                       post.author_key)
        links = _fold(existing, post) if existing is not None else None
    if existing is None:
        return False
    _journal(post, "dup", order_id=existing,
             dup={"order": existing, "how": "hash", "ratio": 1.0, "before_stage_2": True})
    log.info("%s: exact repost of order %s, stage 2 skipped, %d link(s) on it now",
             post.source, existing, len(links or []))
    # Even when the link was on the order already: a post read again after a
    # failure here is the same repost, and what the bot queues is idempotent.
    await notify.reposted(existing, post.source)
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
        # as its description is the title again or a guess, and the card would
        # pass the guess off as the task: it quotes the listing's own lines
        # instead and says the task, or the vacancy's duties, are behind the
        # link.
        # Folded by the hash of its text alone, like a card made of the text:
        # two employers hiring for one role read to the fuzzy pass as one
        # repost, and the source folds a role across its letters already.
        payload["description"] = post.text
        norm = ""
    async with _publish_lock:
        tier = str(payload.get("tier") or "a")
        found = dedup.match(norm, text_hash, payload.get("client"), FOLDS_INTO.get(tier, (tier,)),
                            payload)
        existing = found[0] if found else None
        if found is not None:
            links = _fold(existing, post)
        else:
            order_id = store.insert_order(
                norm, payload, [post.url], text_hash, dedup.client_key(payload.get("client")),
                post.text, pending_id=_current.get(),
            )
            store.bump(post.source, TIER_COUNTERS.get(str(payload.get("tier")), "maybe"))
            if not payload.get("niches"):
                # Never meant to happen: stage 2 takes no answer that lets a
                # post through without a niche of the catalog (llm._verdict).
                # Should one get here all the same, it reaches nobody — the
                # matching has nothing to match it on — so it is counted and
                # logged as the fault it is, and /last shows it.
                store.bump(post.source, "no_niche")
                log.error("%s: order %s was stored with no niche and reaches nobody: %s",
                          post.source, order_id, post.url)
        # After the order or the fold, not before: a crash in between reads the
        # post again from stage 2. A link the order has already is the same
        # message read twice, and was counted the first time.
        if payload.get("from_text") and (found is None or links is not None):
            store.bump(post.source, "empty")
    if found is not None:
        _journal(post, "dup", order_id=existing,
                 dup={"order": existing, "how": found[1], "ratio": found[2]}, **_noted(payload))
        log.info("%s: repeats order %s, %d link(s) on it now",
                 post.source, existing, len(links or []))
        await notify.reposted(existing, post.source)
        return
    _journal(post, "order", order_id=order_id, **_noted(payload))
    log.info("order %s from %s · tier %s · %s", order_id, post.source,
             payload.get("tier", "a"), str(payload.get("title") or payload.get("role") or "?")[:60])
    await _complete(order_id, payload, post)


async def _complete(order_id: int, payload: dict, post: Post) -> None:
    """The card for an order already stored, and where it went to the journal.

    Also what a restart runs for an order whose card it interrupted. No model
    is asked anything else about the order: what stage 2 read is what the
    card says.
    """
    if payload.get("tier") in UNSENT_TIERS:
        # Stored and counted already; held back on purpose, and the journal
        # says so, so a card nobody saw is told from one that failed to go.
        log.info("order %s is doubtful (tier %s): stored, counted, sent to nobody",
                 order_id, payload.get("tier"))
        _carded(post, order_id, held="doubtful")
        return
    # Reposts folded in before the card went out (a restart, a Telegram that
    # was down): send it with every link it has by now, not only the first.
    row = store.get_order(order_id)
    await notify.deliver(order_id, payload, json.loads(row["links"]) if row else [post.url])
    _carded(post, order_id)


def _carded(post: Post, order_id: int, held: str | None = None) -> None:
    """Where the card went, to the journal: the readers — DMs and Team
    groups — that have it or are owed it in the outbox (and the group
    topics, for a card an older version sent there). `held` says why it was
    sent to nobody on purpose. None of either, no `held` and no DRY_RUN is a
    card nobody saw. Never raises."""
    try:
        chats = [r["chat_id"] for r in store.list_deliveries(order_id)]
        reach = store.reach(order_id)
        card = {"topics": sum(c < 0 and store.group_at(c) is None for c in chats),
                "dms": reach["sent"] + reach["queued"]}
        if held:
            card["held"] = held
        if cfg.dry_run:
            card["dry_run"] = True
    except Exception:
        log.warning("journal: could not count where order %s went", order_id, exc_info=True)
        return
    _journal(post, None, card=card)


async def learn_country(source: str, posts: list | None = None) -> str | None:
    """Work out which country a feed is from by what its posts give away — the
    journal's, or `posts`, a new feed's history the journal has not seen — and
    keep it. The feed's country after that, an admin's word first."""
    if posts is None:
        posts = store.feed_posts(source)
    # Thousands of posts against every sign: up to a second or two, and not
    # the event loop's.
    country = await asyncio.to_thread(facts.country_of_feed, posts)
    if country is not None:
        store.learn_feed_country(source, country)
    return store.feed_country(source)


async def _feed_country(post: Post) -> str | None:
    """The country of a post that does not say it, by its feed. An admin's
    /geo is for all of the feed's posts; what was learned from the Cyrillic
    ones is for those only, and is looked at again once a day."""
    row = store.feed_countries().get(post.source)
    if row and row["by"] is not None:
        return row["country"] or None
    if not facts.is_cyrillic(post.text):
        return None
    if _learned.get(post.source) != (today := store.day()):
        await learn_country(post.source)
        _learned[post.source] = today
    return store.feed_country(post.source)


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
            payload = await llm.parse(post.context, post.text, post.about,
                                      title_only=post.title_only)
        except Exception as exc:
            # Not "not an order": that is how a night of rate limits once went
            # into "мимо". The post is set aside and tried again (_setback).
            raise NoVerdict(f"{type(exc).__name__}: {exc}") from exc
        # Once the verdict is in, not before a call that may wait out a night.
        store.bump(post.source, "smart")
    # The prompt says the same of a job alert's listing; this is for the model
    # that reads a contract title as an order all the same.
    if payload and post.vacancy and not payload.get("reject"):
        payload.update(section="vacancy", tier="v")
    answer = llm.last_answer.get() or {}
    outcome, reason = stage_2_outcome(payload)
    # The whole answer, the tier and the verbatim quote included: "why did this
    # not come through" is answered here or nowhere. And the answer as the
    # model wrote it, before the code read its reason, section and niches.
    _journal(post, outcome if outcome != "order" else None, reason=reason,
             stage2={"model": answer.get("model"), "prompt": llm.PROMPTS["parse"],
                     "context": list(llm.shown(post.context)),
                     "answer": answer.get("data", payload), "raw": answer.get("raw")})
    if payload is None:
        # Not an offer of work at all. Counted, because a source that produces
        # nothing but these is the source worth removing.
        store.bump(post.source, "dropped")
        log.info("%s: not an offer of work", post.source)
        return
    if outcome == "rejected":
        # Per-reason, so /stats can show what the strict gate is actually
        # catching: work outside the niches, self-promo, ads, digests, bait,
        # closed or unpaid work. Counted, not delivered — nobody wants these
        # in either section.
        store.bump(post.source, f"rej:{reason}")
        log.info("%s: rejected as %s, not delivered", post.source, reason)
        return
    payload.setdefault("client", None)
    payload["client"] = payload.get("client") or post.author
    # For the card's footer: which feed, and when the client posted — which is
    # not when the card arrives, for a feed read late or with a lag.
    payload["source"] = post.source
    payload["posted_at"] = post.created_at
    # The model reads the country only where the post names it. Where it does
    # not, the post may still give it away — «таргет в ВК», a +380 number — and
    # failing that its feed does: by /geo ("Hiring a Python dev, DM me" from
    # r/daily_techjobs_india) or by what the rest of its posts give away.
    # Only then, the post's own word being the more exact. Ours to write, never
    # the answer's, so `country_from` is dropped first.
    payload.pop("country_from", None)
    if not payload.get("country"):
        if country := facts.country_by_signs(post.text):
            payload.update(country=country, country_from="signs")
        elif country := await _feed_country(post):
            payload.update(country=country, country_from="feed")
    # An order or a vacancy that is only a title: its card says the rest is
    # behind the link, rather than show a description stage 2 could only have
    # guessed.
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
    # Whether that author looks like a bot. Ours to write, never the answer's.
    # ponytail: the read is a third of a second of the loop on a card from a
    # chat, some twenty a day; an index on the author when there are hundreds.
    payload.pop("bot", None)
    if post.account is not None and (bot := bots.judge(
            post, store.posts_near(post.platform, post.author_id))):
        payload["bot"] = bot
    # Blocked while stage 2 was reading it: no card, and no link on anybody's.
    if _is_blocked(post):
        return
    await _publish(payload, post, text_hash)


async def _process(pending_id: int, post: Post, order_id: int | None = None) -> None:
    """Everything after stage 1 for one post, then off the queue.

    Off the queue only with a verdict, or with its card owed to its users in
    the outbox — a queue of its own on disk, which a restart sends on from
    where it stopped. Anything short of that sets it aside for another try
    (_setback) — a stage 2 with no answer, a card that could not be queued.
    A shutdown leaves the row where it is, and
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
    # Chats that have the card already are skipped by the delivery itself.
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
