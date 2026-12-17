"""The journal: what became of every post.

Run through test_pipeline.py at the repo root.
"""

import asyncio
import json
import logging
import random
import sqlite3
import time
from collections import Counter
from datetime import UTC, datetime

from src.tgparser.core import llm, notify, pipeline, store
from src.tgparser.core.config import cfg
from src.tgparser.core.models import Post
from src.tgparser.delivery import telegram as bot
from src.tgparser.delivery import texts, texts_en
from src.tgparser.sources.mail import adapter as mail
from src.tgparser.sources.reddit import adapter as reddit
from src.tgparser.sources.telegram import adapter as reader
from tests.helpers import (
    NICHED,
    ORDER,
    FakeArchive,
    _restart,
    _settle,
    answered,
    api_error,
    archived,
    collecting,
    drain,
    gibberish,
    journalled,
    judge,
    letter,
    moderated,
    other_database,
    post,
    provider,
    queued,
    quick_pipeline,
    subreddits,
    tg,
    wired,
)


def test_the_journal_says_what_became_of_every_post():
    """Every way out of the pipeline, each with the stage, the model and the
    prompt that decided it — the rejected ones most of all, since nothing else
    keeps them."""
    feed = "journal:feed"
    order = "нужен " + gibberish(101)
    texts = {
        "order": order,
        "repost": order,                                  # word for word, later
        "chatter": "погода сегодня отличная",             # stage 1 says no
        "smm": "нужен SMM для кофейни",                   # stage 2 rejects it
        "nothing": "нужен совет, просто спрашиваю",       # not an offer of work
        "empty": "нужен пустой ответ модели",             # an order with no fields: still a card
    }
    sent = []

    async def create(**kw):
        return judge(kw)

    async def go():
        drain()
        for key in ("order", "chatter", "smm", "nothing", "empty"):
            assert await pipeline.sink(post(feed, key, texts[key], f"https://t.me/c/41/{key}"))
        worker = asyncio.create_task(pipeline.run())
        await _settle(lambda: not queued(feed))
        # The repost after the original is an order, so it is folded before stage 2.
        assert await pipeline.sink(post(feed, "repost", texts["repost"], "https://t.me/c/41/r"))
        await _settle(lambda: not queued(feed))
        await _restart(worker)

    with provider(create), quick_pipeline(), wired(sent):
        asyncio.run(go())

    got = {key: journalled(feed, key) for key in texts}
    assert {k: (v["outcome"], v["reason"]) for k, v in got.items()} == {
        "order": ("order", None), "repost": ("dup", None), "chatter": ("stage1", None),
        "smm": ("rejected", "not_niche"), "nothing": ("not_order", None),
        "empty": ("order", None),
    }, got
    assert got["empty"]["note"] == pipeline.FROM_TEXT_NOTE, "and the journal says how it was made"
    first = got["chatter"]["stage1"]
    assert first["model"] == cfg.model_cheap and first["prompt"] == llm.PROMPTS["classify"]
    assert first["size"] == 5 and sorted(v["stage1"]["pos"] for k, v in got.items()
                                         if k != "repost") == [0, 1, 2, 3, 4], \
        "which batch, how big, and where in it"
    second = got["smm"]["stage2"]
    assert second["model"] == cfg.model_smart and second["prompt"] == llm.PROMPTS["parse"]
    assert second["answer"]["reject"] == "not_niche", "the answer as the model gave it"
    assert got["nothing"]["stage2"]["answer"]["is_order"] is False, \
        "a post that is no order at all keeps the answer that said so"
    assert got["order"]["stage2"]["answer"]["tier"] == "a"
    assert got["order"]["order_id"] and got["empty"]["order_id"]
    assert sent == [got["order"]["order_id"]], sent
    assert json.loads(store.get_order(got["empty"]["order_id"])["payload"])["tier"] == "b"
    assert got["empty"]["card"]["held"] == "doubtful", \
        "the empty one is doubtful: kept and sent to nobody, and the journal says it was meant"
    assert got["repost"]["dup"] == {"order": got["order"]["order_id"], "how": "hash",
                                    "ratio": 1.0, "before_stage_2": True}
    assert got["repost"]["stage2"] is None, "folded before stage 2 was asked"
    assert got["chatter"]["post"]["text"] == texts["chatter"] and "raw" not in got["chatter"]["post"]


def test_a_parse_with_nothing_in_it_still_makes_a_card():
    """Stage 2 named a vacancy and filled in no title, stack or description —
    a LinkedIn listing that is only a role, a company and a place, or a Hacker
    News post with several roles. That was dropped as `empty`, and counted in
    /stats as `rej:vacancy`, which reads as the gate doing its job. The card is
    made of the post's own words instead, and counted `empty` on its own."""
    feed = "journal:hollow"
    long_line = "Нужен бот " + gibberish(401, 30)
    no_space = "🔥 " + "x" * 150
    acme, globex = "Acme Widgets", "Globex Corp"
    listings = {
        "role": ("Senior Widget Engineer\nAcme Widgets\nBerlin, Germany", acme),
        "repost": ("Senior Widget Engineer\nAcme Widgets\nBerlin, Germany", acme),
        "rival": ("Senior Widget Engineer\nGlobex Corp\nBerlin, Germany", globex),
        "junior": ("Junior Widget Engineer\nAcme Widgets\nBerlin, Germany", acme),
    }
    orders = {
        "long": "🔥🔥🔥\n________\n" + long_line + "\nОплата сразу.",
        "hard": no_space,
        "bare": "🔥🔥🔥",
        "bare2": "👍👍",
    }
    vacancy = {"is_order": True, "section": "vacancy", "reject": None, "title": None,
               "description": "", "stack": [], **NICHED}
    order = {"is_order": True, "reject": None, "evidence": None, "title": "", "stack": [],
             "description": None, **NICHED}

    async def fake_json_call(model, system, user, check=None):
        candidate = user.split("CANDIDATE:\n", 1)[1]
        return dict(vacancy if any(t == candidate for t, _ in listings.values()) else order)

    assert pipeline.stage_2_outcome(dict(vacancy, tier="v")) == ("order", None)
    assert pipeline.stage_2_outcome(dict(order, tier="b")) == ("order", None), \
        "an answer with nothing in it is kept as an order, a doubtful one"
    posts = {key: post(feed, key, text, f"https://t.me/c/43/{key}", author)
             for key, (text, author) in listings.items()}
    posts.update({key: post(feed, key, text, f"https://t.me/c/43/{key}")
                  for key, text in orders.items()})
    sent: list[int] = []
    saved = llm._json_call
    llm._json_call = fake_json_call
    try:
        with wired(sent):
            for one in posts.values():
                asyncio.run(pipeline._handle(one))
    finally:
        llm._json_call = saved

    got = {key: journalled(feed, key) for key in posts}
    assert {k: v["outcome"] for k, v in got.items()} == dict.fromkeys(posts, "order") | {
        "repost": "dup"}, "two employers hiring for one role, or one for two, are two cards"
    assert all(v["note"] == pipeline.FROM_TEXT_NOTE for v in got.values()), \
        "the journal says the card is the post's own text"
    assert got["repost"]["dup"] == {"order": got["role"]["order_id"], "how": "hash",
                                    "ratio": 1.0}, "the same words are still folded"
    cards = {k: json.loads(store.get_order(k_id)["payload"])
             for k, k_id in ((k, v["order_id"]) for k, v in got.items() if k != "repost")}
    assert sorted(sent) == sorted(got[k]["order_id"] for k, c in cards.items()
                                  if c["tier"] not in pipeline.UNSENT_TIERS), \
        "every card goes out but the doubtful ones, which are kept and counted"
    assert {c["tier"] for c in cards.values()} == {"v", "b"}, "both kinds are among them"
    assert all(c["from_text"] for c in cards.values())

    role = cards["role"]
    assert role["tier"] == "v" and role["title"] == "Senior Widget Engineer", role
    assert role["description"] == listings["role"][0]
    card = bot.render(role, ["https://t.me/c/43/role"])
    assert card.startswith("<b>Senior Widget Engineer</b>\n💼 Вакансия"), card
    assert "Acme Widgets" in card, "the company and the place are on the card"

    title = cards["long"]["title"]
    assert cards["long"]["tier"] == "b", "no quote: a doubtful card, not a lost one"
    assert title.endswith("…") and len(title) <= pipeline.TITLE_FROM_TEXT + 1, title
    assert long_line.startswith(title[:-1]), \
        "the first line with a letter in it, not a rule of underscores, cut at a word"
    assert cards["hard"]["title"] == no_space[:pipeline.TITLE_FROM_TEXT] + "…", \
        "a line with no space to cut at past the first word is cut where it has to be"
    assert cards["bare"]["title"] == cards["bare2"]["title"] == "", "no word to take"
    for lang, named in (("ru", "Заказ"), ("en", texts_en.UNTITLED["order"])):
        with texts.use(lang):
            assert bot.render(cards["bare"], []).startswith(f"<b>{named}</b>\n"), \
                "named for what it is, in its reader's language"

    today = store.day()
    counted = store.stats_between(today, today)[feed]
    assert counted.get("empty") == 8 and counted.get("vacancies") == 3, counted
    assert counted.get("maybe") == 4 and counted.get("dupes") == 1, counted
    assert "rej:vacancy" not in counted, "delivered, so not among what the gate caught"
    assert ("empty", "пустых разборов") in bot.OVERVIEW_LABELS, "and /stats shows it"

    # A send Telegram refused writes its error over the note; the card's
    # second try writes the note back.
    store.journal(feed, "role", None, note="TelegramBadRequest: message thread not found")
    with wired(sent):
        asyncio.run(pipeline._resume(got["role"]["order_id"], posts["role"]))
    assert journalled(feed, "role")["note"] == pipeline.FROM_TEXT_NOTE
    assert store.stats_between(today, today)[feed]["empty"] == 8, "and counts nothing again"


def test_an_order_keeps_where_its_card_went_and_no_model_is_asked_after_stage_2():
    """The topics and DMs the card reached: `order` alone says it was stored,
    not that anybody saw it. Every prompt answered under keeps its text. And
    the two stages are the only calls an order costs: nothing is asked of a
    model about it once stage 2 has read it."""
    feed = "journal:card"
    texts = {"good": "нужен " + gibberish(301), "also": "нужен " + gibberish(302)}
    sent, asked = [], []

    async def create(**kw):
        asked.append(kw["messages"][0]["content"])
        return judge(kw)

    async def deliver(order_id, payload, links):
        sent.append(order_id)
        store.record_delivery(order_id, -100500, 3, 1)
        store.record_delivery(order_id, 4244, 0, 2)

    async def go():
        drain()
        for key, text in texts.items():
            assert await pipeline.sink(post(feed, key, text, f"https://t.me/c/42/{key}"))
        worker = asyncio.create_task(pipeline.run())
        await _settle(lambda: not queued(feed))
        await _restart(worker)

    llm._remembered.clear()
    saved = notify.deliver, cfg.dry_run
    notify.deliver, cfg.dry_run = deliver, False
    try:
        with provider(create), quick_pipeline():
            asyncio.run(go())
    finally:
        notify.deliver, cfg.dry_run = saved

    good, also = journalled(feed, "good"), journalled(feed, "also")
    assert good["outcome"] == also["outcome"] == "order" and len(sent) == 2
    assert good["card"] == also["card"] == {"topics": 1, "dms": 1}, good["card"]
    assert good["score"] is None and good["reply"] is None, "nothing asked, nothing kept"
    assert set(asked) <= {llm.CLASSIFY_PROMPT, llm.PARSE_PROMPT}, \
        "no model is asked anything about an order after stage 2"
    assert asked.count(llm.PARSE_PROMPT) == 2, "stage 2 once per post, and that is the last call"
    kept = dict(store.conn().execute("SELECT version, text FROM prompts").fetchall())
    for name, text in llm.prompts().items():
        assert kept.get(llm._version(text)) == text, f"the {name} prompt's text is kept"


def test_no_post_is_lost_to_a_flaky_provider_and_restarts():
    """What the journal exists to check, checked. The provider rate-limits,
    errs, answers garbage and nothing at all, and the process is stopped three
    times along the way; once the provider is healthy, every post handed over
    has a verdict the journal can name, and every order among them a card."""
    feed = "conserve:feed"
    rng = random.Random(7)
    state = {"flaky": True}
    count = 36
    wanted = {str(i) for i in range(0, count, 3)}
    # Some posts the provider refuses outright for as long as it is flaky —
    # the ones stage 2 strikes out on and sets aside for hours.
    poison = {str(i) for i in range(0, count, 4)}
    texts = {str(i): (f"нужен {gibberish(1000 + i)}" if str(i) in wanted
                      else f"болтовня {gibberish(2000 + i, 3)}")
             + (" яд" if str(i) in poison else "") for i in range(count)}
    sent = []
    cards = Counter()

    async def deliver(order_id, payload, links):
        # As the bot does: a chat that has the card is skipped, and one that
        # failed is tried again with the post — so a card goes out once.
        if store.list_deliveries(order_id):
            return
        if state["flaky"] and rng.random() < 0.8:
            # Mostly down while the provider is: orders pile up with no card,
            # and the restarts land on them.
            raise RuntimeError("TelegramNetworkError: request timeout")
        cards[order_id] += 1
        store.record_delivery(order_id, 7, 0, order_id)
        sent.append(order_id)

    async def create(**kw):
        if state["flaky"]:
            stage_1 = kw["messages"][0]["content"] == llm.CLASSIFY_PROMPT
            if not stage_1 and " яд" in kw["messages"][1]["content"]:
                raise moderated()
            roll = rng.random()
            if stage_1 and roll < 0.25:
                # Refused the batch every time: stage 1 passes it through whole.
                raise moderated()
            if roll < 0.4:
                raise api_error(429, {"error": {"message": "Rate limit exceeded"}})
            if roll < 0.55:
                raise api_error(503, {"error": {"message": "upstream error"}})
            if roll < 0.65:
                return answered("извините, не могу")
            if roll < 0.7:
                return answered("")
        return judge(kw)

    async def go():
        drain()
        for i in range(count):
            assert await pipeline.sink(post(feed, str(i), texts[str(i)], f"https://t.me/c/43/{i}"))
        worker = asyncio.create_task(pipeline.run())
        # Restarts spread over the whole flaky stretch, so some land on posts
        # at stage 2 and some on orders whose card has not gone out.
        for _ in range(8):
            await asyncio.sleep(rng.uniform(0.05, 0.15))
            worker = await _restart(worker)
        await asyncio.sleep(0.2)
        state["flaky"] = False
        await _settle(lambda: not queued(feed), seconds=30)
        await _restart(worker)

    saved = pipeline.STRUCK_OUT_EVERY
    pipeline.STRUCK_OUT_EVERY = 0.05
    quiet = [logging.getLogger(name) for name in
             ("src.tgparser.core.pipeline", "src.tgparser.core.llm")]
    levels = [q.level for q in quiet]
    for q in quiet:
        q.setLevel(logging.CRITICAL)
    try:
        with provider(create, retry_min=0.01, retry_max=0.03), quick_pipeline(), wired(sent):
            notify.deliver = deliver
            asyncio.run(go())
    finally:
        pipeline.STRUCK_OUT_EVERY = saved
        for q, level in zip(quiet, levels, strict=True):
            q.setLevel(level)
    assert all(n == 1 for n in cards.values()), f"a card went out twice: {cards}"

    for i in range(count):
        row = journalled(feed, str(i))
        assert row["outcome"] in store.JOURNAL_FINAL, (i, row["outcome"], row["note"])
        if str(i) in wanted:
            assert row["outcome"] == "order", (i, row["outcome"], row["reason"], row["note"])
            assert store.get_order(row["order_id"]) is not None
            assert row["order_id"] in sent, f"order {row['order_id']} was stored and never sent"
        else:
            assert row["outcome"] in ("stage1", "not_order"), (i, row["outcome"])


def test_what_a_source_turns_away_is_journalled_once_and_never_over_a_verdict():
    """A Telegram message with nothing but a picture, a forum letter whose
    subject reads as a contractor's, a subreddit post too old to be new: none
    reaches the models, so the journal is the only place they show up."""
    class Photo:
        pass

    class Message:
        id, raw_text, media, sender = 77, "", Photo(), None
        date = datetime.now(UTC)

    chat = {"tg_id": -1009001, "username": "skipchat", "title": "Skip chat"}
    assert asyncio.run(tg._offer(chat, Message())) is False
    row = journalled(reader.source_key(-1009001), "77")
    assert (row["outcome"], row["reason"], row["note"]) == ("skipped", "no_text", "Photo")
    assert row["post"]["url"] == "https://t.me/skipchat/77"

    promo = letter(x_discourse_topic_id="77001", body="We build n8n flows for you. DM me.\n",
                   subject="[n8n Community] [Jobs] Integrator for hire")

    async def mailbox():
        return await mail._handle(promo, 5, collecting([]))

    assert asyncio.run(mailbox()) == "self_promo"
    row = journalled(mail.FORUMS[0].source, "77001")
    assert (row["outcome"], row["reason"]) == ("skipped", "self_promo")
    assert "We build n8n flows" in row["post"]["text"], "the whole letter, to read back"

    # Hidden by Reddit when the archive read it: its title alone, and why.
    now = time.time()
    archive = FakeArchive([archived("jr1", "journalsub", now - 120, removed="moderator"),
                           archived("jr2", "journalsub", now - 60)])
    with subreddits("journalsub", at=int(now - 3600)):
        asyncio.run(reddit.RedditSource()._poll(archive, pipeline.sink))
        drain()
    row = journalled("reddit:journalsub", "jr1")
    assert (row["outcome"], row["reason"], row["note"]) == ("skipped", "removed", "moderator")
    assert journalled("reddit:journalsub", "jr2")["outcome"] == "queued"

    # A post read when it was new, and seen again as old a poll later, keeps
    # what the pipeline made of it.
    store.journal("reddit:journalsub", "jr2", "order", order_id=1)
    pipeline.skipped(post("reddit:journalsub", "jr2", "x", "u"), "too_old")
    assert journalled("reddit:journalsub", "jr2")["outcome"] == "order"
    # And one whose row is gone — swept, or never written before the journal —
    # is still no post nobody read, as long as its claim says it was.
    store.conn().execute("DELETE FROM journal WHERE external_id = 'jr2'")
    store.conn().commit()
    pipeline.skipped(post("reddit:journalsub", "jr2", "x", "u"), "too_old")
    assert store.journal_row("reddit:journalsub", "jr2") is None
    # Written once: the reason a source first gave stands.
    pipeline.skipped(post("reddit:journalsub", "jr1", "x", "u"), "before_added")
    assert journalled("reddit:journalsub", "jr1")["reason"] == "removed"


def test_the_journal_outlives_a_claim_and_names_what_was_given_up():
    """Kept JOURNAL_DAYS by its last write, and a post the week-long sweep
    gives up on says so instead of vanishing from the queue."""
    import tempfile

    with tempfile.TemporaryDirectory() as tmp, other_database(f"{tmp}/journal.db"):
        for i in ("1", "2", "4"):
            assert asyncio.run(pipeline.sink(post("keep:feed", i, f"нужен бот {i}", f"u{i}")))
        conn = store.conn()
        conn.execute("UPDATE pending SET at = at - ? WHERE external_id = '1'",
                     (store.CLAIM_KEEP + 60,))
        # 2 is done with, 4 still waits: an old row goes only with its post.
        conn.execute("DELETE FROM pending WHERE external_id = '2'")
        conn.execute("UPDATE journal SET updated = updated - ? WHERE external_id IN ('2', '4')",
                     (cfg.journal_days * 86400 + 60,))
        conn.commit()
        quiet = logging.getLogger("src.tgparser.core.store")
        level = quiet.level
        quiet.setLevel(logging.CRITICAL)
        try:
            store.prune_seen()
        finally:
            quiet.setLevel(level)
        assert store.journal_row("keep:feed", "1")["outcome"] == "gave_up"
        assert store.journal_row("keep:feed", "2") is None, "past JOURNAL_DAYS, gone"
        assert store.journal_row("keep:feed", "4") is not None, \
            "but not while its post is queued: the give-up has to have a row to write to"

        saved = cfg.journal_days
        cfg.journal_days = 0
        try:
            assert asyncio.run(pipeline.sink(post("keep:feed", "3", "нужен бот", "u3")))
            assert store.journal_row("keep:feed", "3") is None, "0 keeps no journal at all"
        finally:
            cfg.journal_days = saved


def test_a_journal_that_will_not_write_costs_no_post():
    """Bookkeeping: a journal the database refuses is logged, and the post
    goes on to its card as if nothing happened."""
    feed = "nojournal:feed"
    sent = []

    def broken(*args, **kwargs):
        raise sqlite3.OperationalError("database or disk is full")

    async def create(**kw):
        return judge(kw)

    async def go():
        drain()
        assert await pipeline.sink(post(feed, "1", "нужен " + gibberish(303), "https://t.me/c/44/1"))
        worker = asyncio.create_task(pipeline.run())
        await _settle(lambda: not queued(feed))
        await _restart(worker)

    saved = store.journal, store.journal_open
    store.journal = store.journal_open = broken
    quiet = logging.getLogger("src.tgparser.core.pipeline")
    level = quiet.level
    quiet.setLevel(logging.CRITICAL)
    try:
        with provider(create), quick_pipeline(), wired(sent):
            asyncio.run(go())
    finally:
        store.journal, store.journal_open = saved
        quiet.setLevel(level)
    assert len(sent) == 1, "the card went out all the same"


def test_the_journal_keeps_the_ways_a_post_gets_stuck():
    """The paths a happy run never takes: stage 2 striking out, stage 1 giving
    up on one post or on a whole batch, a queued row nobody can read, a card
    that failed after its order — each says so in its row."""
    model = cfg.model_smart

    def queued_post(feed: str, stage: int) -> tuple[int, Post]:
        item = post(feed, "1", "нужен бот, который застрянет", f"https://t.me/c/45/{feed}")
        assert asyncio.run(pipeline.sink(item))
        pid = queued(feed)[0]["id"]
        if stage:
            store.screened([pid], [])
        return pid, item

    def strike_out(pid: int, item: Post, stage: int, spec: str) -> None:
        pipeline._marks[pid] = llm.answered(spec)
        for _ in range(pipeline.STRIKES):
            llm._answered[spec] = llm.answered(spec) + 1  # others were answered meanwhile
            pipeline._setback(pid, item, spec, stage=stage, error="BadRequestError: refused")

    quiet = logging.getLogger("src.tgparser.core.pipeline")
    level = quiet.level
    quiet.setLevel(logging.CRITICAL)
    try:
        pid, item = queued_post("stuck2:feed", 1)
        strike_out(pid, item, 1, model)
        row = journalled("stuck2:feed", "1")
        assert (row["outcome"], row["tries"], row["note"]) == (
            "unparsed", pipeline.STRIKES, "BadRequestError: refused"), row

        pid, item = queued_post("stuck1:feed", 0)
        strike_out(pid, item, 0, cfg.model_cheap)
        row = journalled("stuck1:feed", "1")
        assert row["outcome"] == "passed" and row["stage1"]["struck_out"] is True, row

        # A card that failed after its order: still the order it is.
        pid, item = queued_post("stuckcard:feed", 1)
        store.journal(item.source, item.external_id, "order", order_id=99)
        pipeline._marks[pid] = llm.answered(model)
        for _ in range(pipeline.STRIKES + 1):
            pipeline._setback(pid, item, None, stage=1, error="TelegramNetworkError")
        row = journalled("stuckcard:feed", "1")
        assert (row["outcome"], row["order_id"]) == ("order", 99), row
    finally:
        quiet.setLevel(level)
        pipeline._marks.clear()
        for feed in ("stuck2:feed", "stuck1:feed", "stuckcard:feed"):
            store.done(r["id"] for r in queued(feed))

    async def garbage(**kw):
        return answered("сейчас не могу")

    pid, item = queued_post("fallback:feed", 0)
    quiet = logging.getLogger("src.tgparser.core.llm")
    level = quiet.level
    quiet.setLevel(logging.CRITICAL)
    try:
        with provider(garbage):
            asyncio.run(pipeline._screen([(pid, item)]))
    finally:
        quiet.setLevel(level)
    row = journalled("fallback:feed", "1")
    assert row["outcome"] == "passed" and row["stage1"]["fallback"], \
        "a batch stage 1 never read is passed through, and says so"
    store.done(r["id"] for r in queued("fallback:feed"))

    store.enqueue("broken:feed", "1", "{not json")
    store.conn().execute("UPDATE pending SET stage = 1 WHERE source = 'broken:feed'")
    store.conn().commit()
    quiet = logging.getLogger("src.tgparser.core.pipeline")
    quiet.setLevel(logging.CRITICAL)
    try:
        pipeline._dispatch()
    finally:
        quiet.setLevel(level)
        pipeline._running.clear()
    assert journalled("broken:feed", "1")["outcome"] == "unreadable"
    assert not queued("broken:feed")


def test_a_fold_and_a_resumed_card_are_journalled_by_the_pipeline():
    """A reworded repost folded after stage 2 says which order and how close,
    and a post whose card a restart finishes says `order` — or, its order gone,
    that the card was given up on."""
    first = dict(ORDER, **NICHED, role="Журнальный фаззи", stack=["fuzzyjournal", "Postgres"],
                 description="Нужно допилить REST API склада журнального теста и покрыть тестами.",
                 client="@fuzzyjournal")
    again = dict(first, description="Требуется доработать REST API склада журнального теста и тесты.")
    answers = iter([first, again])
    sent = []

    async def fake_parse(context, candidate, about="", title_only=False):
        return dict(next(answers), tier="a", reject=None, is_order=True)

    saved = llm.parse
    llm.parse = fake_parse
    try:
        with wired(sent):
            asyncio.run(pipeline._handle(post("fold:feed", "1", "склад журнального теста",
                                              "https://t.me/c/46/1", "@fuzzyjournal")))
            asyncio.run(pipeline._handle(post("fold:feed", "2", "склад журнального теста, повтор",
                                              "https://t.me/c/46/2", "@fuzzyjournal")))
    finally:
        llm.parse = saved
    original = journalled("fold:feed", "1")
    folded = journalled("fold:feed", "2")
    assert original["outcome"] == "order" and folded["outcome"] == "dup", (original, folded)
    assert folded["dup"]["order"] == original["order_id"] and folded["dup"]["how"] == "fuzzy"
    assert cfg.dedup_ratio_client <= folded["dup"]["ratio"] < 1, folded["dup"]
    assert folded["stage2"]["answer"]["description"] == again["description"]

    # A post queued before the journal, its order stored and its card not sent.
    item = post("resume:feed", "1", "нужен бот после рестарта", "https://t.me/c/47/1")
    oid = store.insert_order("resume journal", {"title": "x", "tier": "a"}, [item.url])
    with wired(sent):
        asyncio.run(pipeline._resume(oid, item))
        asyncio.run(pipeline._resume(10**9, post("resume:feed", "2", "x", "u")))
    assert (journalled("resume:feed", "1")["outcome"], sent[-1]) == ("order", oid)
    gone = journalled("resume:feed", "2")
    assert gone["outcome"] == "gave_up" and "gone" in gone["note"], gone


def test_journal_refuses_what_it_has_no_column_for():
    """A typo in an outcome or a field is a bug to hear about at once, not a
    row quietly written wrong."""
    for bad in (lambda: store.journal("x:y", "1", "ordr"),
                lambda: store.journal("x:y", "1", "order", tier="a")):
        try:
            bad()
        except ValueError:
            continue
        raise AssertionError("an unknown outcome or field was written")
