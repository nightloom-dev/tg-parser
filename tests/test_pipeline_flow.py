"""The queue: no post is lost to an outage, a restart or a broken delivery.

Run through test_pipeline.py at the repo root.
"""

import asyncio
import logging
import time
from collections import Counter

from src.tgparser.core import llm, notify, pipeline, store
from src.tgparser.core.config import cfg
from src.tgparser.core.models import Post
from src.tgparser.delivery import telegram as bot
from tests.helpers import (
    ORDER,
    _restart,
    _settle,
    answered,
    api_error,
    drain,
    moderated,
    post,
    provider,
    queued,
    quick_pipeline,
    stage_1_answers_all,
)


def test_stage_2_without_a_verdict_is_not_counted_as_anything():
    """No verdict is not "not an order", and not "разобрано" either: the post
    is handed back to be set aside, and nothing is counted yet."""
    source = "noverdict:feed"

    async def refused(context, candidate, about=""):
        raise api_error(400, {"error": {"message": "Provider returned error"}})

    saved = llm.parse
    llm.parse = refused
    try:
        asyncio.run(pipeline._handle(post(source, "1", "нужен бот на aiogram", "https://t.me/c/9/1")))
    except pipeline.NoVerdict:
        pass
    else:
        raise AssertionError("no verdict is raised, for the post to be set aside")
    finally:
        llm.parse = saved
    today = store.day()
    assert source not in store.stats_between(today, today)


def test_posts_wait_out_an_outage_and_a_restart_in_the_queue():
    """The whole of it: the provider goes down, the posts stay queued, the
    process restarts in the middle, and once the provider is back every post
    gets its verdict — and only then leaves the queue."""
    feed = "outage:feed"
    state = {"down": True}

    async def create(**kw):
        if state["down"]:
            raise api_error(429, {"error": {"message": "Rate limit exceeded"}})
        if kw["model"] == cfg.model_cheap:
            return stage_1_answers_all(kw)
        return answered('{"is_order": false}')

    async def go():
        drain()
        for i in range(3):
            assert await pipeline.sink(post(feed, str(i), f"нужен бот {i}", f"https://t.me/c/5/{i}"))
        worker = asyncio.create_task(pipeline.run())
        await _settle(lambda: llm._gate(cfg.model_cheap).fails >= 3)
        assert store.pending_count() == 3, "nothing leaves the queue while the provider is down"
        # A restart in the middle of the outage: a deploy, a crash, a reboot.
        worker = await _restart(worker)
        assert store.pending_count() == 3, "and nothing is lost to a restart"
        await asyncio.sleep(0.05)
        assert store.pending_count() == 3
        state["down"] = False
        await _settle(lambda: store.pending_count() == 0)
        await _restart(worker)

    with provider(create, retry_min=0.01, retry_max=0.02) as alerts, quick_pipeline():
        asyncio.run(go())
    today = store.day()
    counts = store.stats_between(today, today)[feed]
    assert counts["seen"] == 3 and counts["cheap"] == 3, \
        "read once, however long it waited and however often it was restarted"
    assert counts["dropped"] == 3 and "unparsed" not in counts, \
        "each got a verdict from the model, and not while it was away"
    assert any("в очереди 3" in text for text in alerts), "the alert counts the backlog"
    assert "снова отвечает" in alerts[-1]


def test_a_model_that_refuses_everyone_holds_the_posts():
    """A model that answers every request with the same 400 — a setting it does
    not support, say — is down in all but name. Nothing counts against the
    posts while nobody is answered; they are read once it is fixed."""
    feed = "misconfigured:feed"
    state = {"broken": True}

    async def create(**kw):
        if kw["model"] == cfg.model_cheap:
            return stage_1_answers_all(kw)
        if state["broken"]:
            raise api_error(400, {"error": {"message": "response_format is not supported"}})
        return answered('{"is_order": false}')

    async def go():
        drain()
        assert await pipeline.sink(post(feed, "1", "нужен бот", "https://t.me/c/7/1"))
        worker = asyncio.create_task(pipeline.run())
        await _settle(lambda: queued(feed) and queued(feed)[0]["fails"] >= 3)
        row = queued(feed)[0]
        assert row["strikes"] == 0, "nobody was answered, so none of it is the post's fault"
        state["broken"] = False
        await _settle(lambda: not queued(feed))
        await _restart(worker)

    with provider(create, retry_min=0.01, retry_max=0.02), quick_pipeline():
        asyncio.run(go())
    today = store.day()
    counts = store.stats_between(today, today)[feed]
    assert counts["dropped"] == 1 and "unparsed" not in counts, counts


def test_bad_posts_are_set_aside_and_do_not_hold_stage_2():
    """Five posts that fail on their own merits — moderation here — used to
    take all five stage-2 slots and wait for evidence that could never come.
    They are set aside between tries now: the other posts get their verdicts,
    and the bad ones strike out, are counted, and stay queued, not deleted."""
    feed = "moderated:feed"

    async def create(**kw):
        if kw["model"] == cfg.model_cheap:
            return stage_1_answers_all(kw)
        if "POISON" in kw["messages"][1]["content"]:
            raise moderated()
        return answered('{"is_order": false}')

    async def go():
        drain()
        for i in range(5):
            assert await pipeline.sink(post(feed, f"p{i}", f"POISON {i}", f"https://t.me/c/8/p{i}"))
        worker = asyncio.create_task(pipeline.run())
        n = 0
        # Traffic, as there always is: the posts that get answered are what
        # tells the bad ones apart from a model that is down.
        while any(row["strikes"] < pipeline.STRIKES for row in queued(feed)) and n < 400:
            n += 1
            await pipeline.sink(post(feed, f"ok{n}", f"нужен бот {n}", f"https://t.me/c/8/ok{n}"))
            await asyncio.sleep(0.02)
        await _settle(lambda: len(queued(feed)) == 5)
        rows = queued(feed)
        assert all(r["strikes"] >= pipeline.STRIKES for r in rows), [dict(r) for r in rows]
        assert all(r["not_before"] > time.time() + pipeline.STRUCK_OUT_EVERY / 2 for r in rows), \
            "struck out: tried again only rarely"
        await _restart(worker)
        return n

    with provider(create, retry_min=0.01, retry_max=0.02), quick_pipeline():
        sent = asyncio.run(go())
    today = store.day()
    counts = store.stats_between(today, today)[feed]
    assert counts["dropped"] == sent, "every other post got its verdict meanwhile"
    assert counts["unparsed"] == 5, "each bad one counted once"
    store.done(row["id"] for row in queued(feed))


def test_a_poison_message_alone_does_not_stall_stage_1():
    """A message that makes stage 1 fail like an outage, alone in its batch —
    the quiet hours — used to hold stage 1 for every source, for ever. It is
    set aside, the posts after it are read, and once it has failed while they
    were answered it goes to stage 2 on its own."""
    feed = "stall:feed"

    async def create(**kw):
        text = kw["messages"][1]["content"]
        if kw["model"] == cfg.model_cheap:
            if "POISON" in text:
                raise api_error(502, {"error": {"message": "provider returned error"}})
            return stage_1_answers_all(kw)
        return answered('{"is_order": false}')

    async def go():
        drain()
        assert await pipeline.sink(post(feed, "p", "POISON", "https://t.me/c/10/p"))
        worker = asyncio.create_task(pipeline.run())
        n = 0
        while queued(feed) and n < 400:
            n += 1
            await pipeline.sink(post(feed, f"ok{n}", f"нужен бот {n}", f"https://t.me/c/10/ok{n}"))
            await asyncio.sleep(0.02)
        await _settle(lambda: not queued(feed))
        await _restart(worker)
        return n

    with provider(create, retry_min=0.01, retry_max=0.02), quick_pipeline():
        sent = asyncio.run(go())
    today = store.day()
    counts = store.stats_between(today, today)[feed]
    assert counts["dropped"] == sent + 1, "all of them read, the poison one by stage 2"


def test_posts_are_not_lost_to_a_provider_failing_at_random():
    """On a bad day a free route fails most requests at random. A post that was
    only unlucky used to strike out and be deleted; now every one of them gets
    its verdict, however many tries it takes."""
    feed = "flaky:feed"
    calls = Counter()

    async def create(**kw):
        calls[kw["model"]] += 1
        if calls[kw["model"]] % 4:  # three in four fail
            raise api_error(503, {"error": {"message": "upstream error"}})
        if kw["model"] == cfg.model_cheap:
            return stage_1_answers_all(kw)
        return answered('{"is_order": false}')

    async def go():
        drain()
        for i in range(12):
            assert await pipeline.sink(post(feed, str(i), f"нужен бот {i}", f"https://t.me/c/11/{i}"))
        worker = asyncio.create_task(pipeline.run())
        await _settle(lambda: not queued(feed), 20)
        await _restart(worker)

    saved = pipeline.STRUCK_OUT_EVERY
    pipeline.STRUCK_OUT_EVERY = 0.05
    try:
        with provider(create, retry_min=0.01, retry_max=0.02), quick_pipeline():
            asyncio.run(go())
    finally:
        pipeline.STRUCK_OUT_EVERY = saved
    today = store.day()
    assert store.stats_between(today, today)[feed]["dropped"] == 12


def test_a_card_telegram_would_not_take_is_sent_later():
    """The order was stored, Telegram timed out, and the post left the queue
    all the same: an order nobody was ever sent. The post stays queued now,
    and its card goes out on the next try — once, and with the order it is."""
    feed = "telegram-down:feed"
    fresh = dict(ORDER, role="Инженер доставки", stack=["aiogram"],
                 description="Нужно, чтобы карточка доходила, даже если Telegram лёг.")
    sent, attempts = [], Counter()

    async def fake_classify(texts):
        return [True] * len(texts)

    async def fake_parse(context, candidate, about=""):
        attempts["parse"] += 1
        return dict(fresh, tier="a", reject=None, is_order=True)

    async def fake_draft(payload, text):
        return None

    async def flaky_deliver(order_id, payload, links):
        attempts["deliver"] += 1
        if attempts["deliver"] == 1:
            raise RuntimeError("TelegramNetworkError: request timeout")
        sent.append(order_id)

    async def go():
        drain()
        assert await pipeline.sink(post(feed, "1", "нужен бот, который дойдёт", "https://t.me/c/12/1"))
        worker = asyncio.create_task(pipeline.run())
        await _settle(lambda: not queued(feed))
        await _restart(worker)

    saved = llm.classify, llm.parse, llm.draft_reply, notify.deliver, cfg.score_tiers
    llm.classify, llm.parse, llm.draft_reply = fake_classify, fake_parse, fake_draft
    notify.deliver, cfg.score_tiers = flaky_deliver, frozenset()
    quiet = logging.getLogger("src.tgparser.core.pipeline")
    level = quiet.level
    quiet.setLevel(logging.CRITICAL)
    try:
        with provider(None, retry_min=0.01, retry_max=0.02), quick_pipeline():
            asyncio.run(go())
    finally:
        llm.classify, llm.parse, llm.draft_reply, notify.deliver, cfg.score_tiers = saved
        quiet.setLevel(level)
    assert len(sent) == 1 and attempts["deliver"] == 2, (sent, attempts)
    assert attempts["parse"] == 1, "the retry goes to the card, not back through stage 2"
    today = store.day()
    assert store.stats_between(today, today)[feed]["orders"] == 1


def test_a_restart_goes_on_from_where_the_post_was():
    """Past stage 1, a restart goes straight to stage 2 — stage 1 is neither
    billed nor counted twice. Past the order, it finishes the card: that post
    used to be folded into its own order, and the card was never sent."""
    feed = "restart:feed"
    fresh = dict(ORDER, role="Инженер по восстановлению", stack=["sqlite"],
                 description="Нужно, чтобы бот переживал перезапуск на любом шаге.")
    hang = {"parse": True, "score": True}
    sent, calls = [], Counter()

    async def fake_classify(texts):
        calls["classify"] += 1
        return [True] * len(texts)

    async def fake_parse(context, candidate, about=""):
        calls["parse"] += 1
        while hang["parse"]:
            await asyncio.sleep(0.01)
        return dict(fresh, tier="a", reject=None, is_order=True)

    async def fake_score(payload, text, posted_at=0):
        calls["score"] += 1
        while hang["score"]:
            await asyncio.sleep(0.01)
        return {"n": 5, "summary": "ядро", "cases": [], "stale": False}

    async def fake_draft(payload, text):
        return None

    async def fake_deliver(order_id, payload, links):
        sent.append((order_id, payload.get("score", {}).get("n")))

    async def go():
        drain()
        assert await pipeline.sink(post(feed, "1", "нужен бот, который переживёт рестарт",
                                        "https://t.me/c/6/1"))
        worker = asyncio.create_task(pipeline.run())
        await _settle(lambda: calls["parse"] == 1)
        worker = await _restart(worker)  # stopped in the middle of stage 2
        await _settle(lambda: calls["parse"] == 2)
        assert calls["classify"] == 1, "stage 1 is not asked twice about the same post"
        hang["parse"] = False
        await _settle(lambda: calls["score"] == 1)
        row = store.conn().execute("SELECT order_id FROM pending").fetchone()
        assert row and row["order_id"], "the order is written against the post it came from"
        worker = await _restart(worker)  # stopped with the order stored and no card sent
        hang["score"] = False
        await _settle(lambda: store.pending_count() == 0)
        await _restart(worker)

    saved = (llm.classify, llm.parse, llm.score_order, llm.draft_reply, notify.deliver,
             cfg.score_tiers)
    llm.classify, llm.parse, llm.score_order, llm.draft_reply = (
        fake_classify, fake_parse, fake_score, fake_draft)
    notify.deliver, cfg.score_tiers = fake_deliver, frozenset({"a"})
    try:
        with quick_pipeline():
            asyncio.run(go())
    finally:
        (llm.classify, llm.parse, llm.score_order, llm.draft_reply, notify.deliver,
         cfg.score_tiers) = saved
    assert len(sent) == 1 and sent[0][1] == 5, f"the card went out once, scored: {sent}"
    today = store.day()
    counts = store.stats_between(today, today)[feed]
    assert counts["cheap"] == counts["passed"] == counts["smart"] == counts["orders"] == 1, counts
    assert "dupes" not in counts, "the post is not a repost of itself"


def test_a_resumed_card_skips_whoever_already_has_it():
    order_id = store.insert_order("resume fixture", dict(ORDER, tier="a"), ["l"])
    store.record_delivery(order_id, -100301, 0, 11)
    sent = []

    async def fake_send(chat_id, thread_id, text, markup=None, silent=False):
        sent.append(chat_id)
        return type("M", (), {"message_id": 12})()

    saved = bot._send, bot._destinations, cfg.dry_run
    bot._send, cfg.dry_run = fake_send, False
    bot._destinations = lambda tier="a": [(-100301, 0), (-100302, 0)]
    try:
        asyncio.run(bot.deliver(order_id, dict(ORDER, tier="a"), ["l"]))
    finally:
        bot._send, bot._destinations, cfg.dry_run = saved
    assert sent == [-100302], "a second card only where there was none"


def test_sink_claims_each_post_once_per_source():
    """The one place dedup by (source, external_id) happens, so that a new
    platform cannot get it subtly wrong on its own."""
    # A feed of its own, so the count below is this test's and nobody else's.
    feed = "demo:feed"

    # Queued is stored: the row is all there is of a post until the pipeline
    # is done with it, so it has to come back exactly as it went in.
    whole = Post(source=feed, external_id="abc123", text="нужен бот", url="https://demo.test/1",
                 author="@client", created_at=1700000000, context=("до", "него"),
                 raw={"chat_id": -1, "nested": [1, {"a": None}]})

    async def go():
        drain()  # whatever an earlier check left queued is not this one's
        assert await pipeline.sink(whole) is True
        assert await pipeline.sink(whole) is False, "the same post is never queued twice"
        # The same id on another platform is a different post entirely — which
        # is why the claim key carries the source.
        assert await pipeline.sink(post("telegram:-1", "abc123", "x", "l")) is True
        return drain()

    drained = asyncio.run(go())
    assert [p.source for p in drained] == [feed, "telegram:-1"], "oldest first"
    assert drained[0] == whole, "context, raw, the date: all of it"
    today = store.day()
    assert store.stats_between(today, today)[feed]["seen"] == 1, \
        "a post counts once, however many times it is offered"


def test_a_missing_delivery_channel_is_loud():
    """Unwired delivery used to log a warning and return. By then the post is
    claimed and the order inserted, so nothing would ever retry it."""
    saved = notify.deliver
    notify.deliver = notify._unwired
    try:
        asyncio.run(notify.deliver(1, {}, []))
    except RuntimeError as exc:
        assert "_wire" in str(exc), "the message must say what was forgotten"
    else:
        raise AssertionError("a dropped order must not look like a delivered one")
    finally:
        notify.deliver = saved
