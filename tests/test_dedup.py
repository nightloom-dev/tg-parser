"""Dedup: fingerprints, the fuzzy match, reposts and the claim ledger.

Run through test_pipeline.py at the repo root.
"""

import asyncio
import json
from difflib import SequenceMatcher

from src.tgparser.core import dedup, llm, notify, pipeline, store
from src.tgparser.core.config import cfg
from src.tgparser.sources.telegram import adapter as reader
from tests.helpers import BOT_ORDER, ORDER, OTHER, REAL, SHOP_ORDER, post

# Two chats, as the pipeline now names them.
CHAT = reader.source_key(-1012)


# Same order, reworded the way a repost actually is.
REPOST = dict(ORDER, description="Требуется доработать REST API магазина и написать тесты.")


# Reworded much harder than REPOST — ~0.68 similar, which sits between the two
# bars: it collapses only when the client handle says it is the same person.
REWORD = {"role": "Backend Python", "stack": ["FastAPI", "PostgreSQL", "Python"],
          "description": "Нужен человек на доработку REST API магазина, плюс тесты."}


def _age(order_id: int, seconds: int) -> None:
    """Backdate one order. Scoped to a single row: every check shares the database."""
    conn = store.conn()
    conn.execute(
        "UPDATE orders SET created_at = created_at - ? WHERE id=?", (seconds, order_id)
    )
    conn.commit()


def test_dedup():
    a, b, c = (dedup.normalize(x) for x in (ORDER, REPOST, OTHER))
    assert a and "backend" in a and "фигма" not in a
    oid = store.insert_order(a, ORDER, ["https://t.me/chat1/10"])
    assert dedup.find_duplicate(b) == oid, "reworded repost must collapse into the original"
    assert dedup.find_duplicate(c) is None, "an unrelated order must not collapse"


def test_fingerprint_ignores_cosmetics():
    """What a repost keeps is the words. Everything around them moves."""
    assert dedup.fingerprint(REAL) == dedup.fingerprint(REAL.upper())
    assert dedup.fingerprint(REAL) == dedup.fingerprint(
        "🔥🔥 Нужен телеграм-бот на python\n\nс оплатой через юкассу — бюджет 40к, срок 2 недели!!!"
    ), "emoji, case, line breaks and punctuation are not part of the message"
    assert dedup.fingerprint(REAL) != dedup.fingerprint(REAL + " UP, всё ещё актуально")
    assert dedup.fingerprint("  ...  ") == "", "a message with no words has no fingerprint"


def test_dedup_window_outlives_the_old_half_hour():
    """The reported bug: delete the post, send it again 40 minutes later, and the
    old 30-minute window had already forgotten it."""
    assert cfg.dedup_window >= 3600, "half an hour is not long enough to catch a repost"
    norm, text_hash = dedup.normalize(SHOP_ORDER), dedup.fingerprint("сверстать 5 страниц")
    oid = store.insert_order(norm, SHOP_ORDER, ["https://t.me/c/9/1"], text_hash)
    _age(oid, 2400)

    assert dedup.find_duplicate(norm, text_hash) == oid, "40 minutes on, still the same order"
    assert dedup.find_duplicate(norm) == oid, "and the fuzzy path agrees"

    # Past the window it is fair game again — otherwise a monthly repost of a
    # standing offer could never be picked up a second time.
    _age(oid, cfg.dedup_window)
    assert dedup.find_duplicate(norm, text_hash) is None


def test_overlap_prefilter_is_what_actually_separates_orders():
    """The prefilter is what makes a day-long window affordable, so it must never
    be the thing that loses a repost."""
    stored = dedup.normalize(ORDER)
    # Same order, rewritten only in case endings — the worst case for matching
    # whole words, and the reason the prefilter compares word stems.
    inflected = dedup.normalize({
        "role": "Backend-разработчика", "stack": ["Python", "FastAPI", "PostgreSQL"],
        "description": "Нужен допил REST API интернет-магазину и покрытие тестов.",
    })
    marks = dedup.shingles(stored)
    assert dedup.overlap(marks, dedup.shingles(inflected)) >= cfg.dedup_overlap
    assert dedup.find_duplicate(inflected) is not None, "inflection is not a new order"

    # And what it buys: SequenceMatcher's own cheap bound compares character
    # counts, which two unrelated Russian texts of similar length always share.
    unrelated = dedup.normalize({
        "role": "DevOps-инженер", "stack": ["Kubernetes", "Terraform"],
        "description": "Перенести кластер в новый регион и настроить мониторинг на Grafana.",
    })
    assert SequenceMatcher(None, stored, unrelated).quick_ratio() > 0.7, \
        "the character bound cannot tell these apart — that is the whole point"
    assert dedup.overlap(marks, dedup.shingles(unrelated)) < cfg.dedup_overlap
    assert dedup.find_duplicate(unrelated) is None


def test_same_client_gets_a_lower_bar():
    """A client reposting their own task rewrites more of it than a copy-paste
    between two chats does, so the same handle buys a lower similarity bar."""
    stored, candidate = dedup.normalize(ORDER), dedup.normalize(REWORD)
    ratio = SequenceMatcher(None, stored, candidate).ratio()
    assert cfg.dedup_ratio_client <= ratio < cfg.dedup_ratio, f"fixture drifted to {ratio:.2f}"

    oid = store.insert_order(
        stored, ORDER, ["https://t.me/c/8/1"], "", dedup.client_key("@ShopOwner")
    )
    assert dedup.find_duplicate(candidate, client="@shopowner") == oid, "same client, one order"
    assert dedup.find_duplicate(candidate, client="@stranger") is None, \
        "a stranger posting something vaguely similar is a different order"
    assert dedup.find_duplicate(candidate) is None, "and so is an order with no client at all"


def test_append_link():
    oid = store.insert_order("unique fingerprint alpha", ORDER, ["https://t.me/a/1"])
    assert store.append_link(oid, "https://t.me/b/2") == ["https://t.me/a/1", "https://t.me/b/2"]
    assert store.append_link(oid, "https://t.me/b/2") is None, "same link must not be added twice"


def test_claim_is_atomic():
    assert store.claim("telegram:-1001", "55") is True
    assert store.claim("telegram:-1001", "55") is False, \
        "a message must never be processed twice"
    assert store.claim("telegram:-1001", "56") is True
    # The key carries the source, so two platforms numbering their posts from
    # 1 cannot claim each other's.
    assert store.claim("reddit:forhire", "55") is True


def test_exact_repost_never_reaches_the_expensive_model():
    """Delete the post, send it again an hour later: new id, new link, same words.

    Nothing upstream notices — `seen` is keyed by message id — so the check has
    to be the text itself, and it has to happen before stage 2 is billed again.
    """
    parsed, edited, delivered = [], [], []

    async def fake_parse(context, candidate, about=""):
        parsed.append(candidate)
        return dict(BOT_ORDER, tier="a", reject=None, is_order=True, client="@botclient")

    async def fake_draft(payload, text):
        return None

    async def fake_deliver(order_id, payload, links):
        delivered.append(order_id)

    async def fake_refresh(order_id, payload, links):
        edited.append(links)

    saved = llm.parse, llm.draft_reply, notify.deliver, notify.refresh
    llm.parse, llm.draft_reply = fake_parse, fake_draft
    notify.deliver, notify.refresh = fake_deliver, fake_refresh
    try:
        def seen(msg_id):
            return post(CHAT, str(msg_id), REAL, f"https://t.me/c/1/{msg_id}", "@botclient")

        asyncio.run(pipeline._handle(seen(1)))
        assert len(delivered) == 1, "the first sighting is an order"
        _age(delivered[0], 3600)
        asyncio.run(pipeline._handle(seen(2)))
    finally:
        llm.parse, llm.draft_reply, notify.deliver, notify.refresh = saved

    assert len(parsed) == 1, "an hour-old exact repost must not be parsed again"
    assert len(delivered) == 1, "and must not open a second card"
    assert edited == [["https://t.me/c/1/1", "https://t.me/c/1/2"]], \
        "the card is rewritten instead — the original link is usually dead by now"
    today = store.day()
    assert store.stats_between(today, today)[CHAT]["dupes"] == 1


def test_a_repost_whose_card_cannot_be_edited_is_still_a_repost():
    """The link is stored before the card is edited. When the edit raised, the
    post was tried again, found its link already there and skipped the edit
    anyway — so the card was never fixed, and a reworded repost was billed to
    stage 2 once more for nothing."""
    parsed, delivered, edits = [], [], []
    text = "Нужен бот записи в барбершоп на aiogram, с оплатой картой и напоминаниями."
    chat = reader.source_key(-1071)

    async def fake_parse(context, candidate, about=""):
        parsed.append(candidate)
        return dict(BOT_ORDER, role="Разработчик бота записи", stack=["aiogram"],
                    description="Бот записи в барбершоп с оплатой и напоминаниями.",
                    tier="a", reject=None, is_order=True, client="@barber")

    async def nothing(*args, **kwargs):
        return None

    async def fake_deliver(order_id, payload, links):
        delivered.append(order_id)

    async def down(order_id, payload, links):
        edits.append(links)
        raise RuntimeError("telegram is down")

    saved = llm.parse, llm.draft_reply, llm.score_order, notify.deliver, notify.refresh
    llm.parse, llm.draft_reply, llm.score_order = fake_parse, nothing, nothing
    notify.deliver, notify.refresh = fake_deliver, down
    try:
        asyncio.run(pipeline._handle(post(chat, "1", text, "https://t.me/c/71/1", "@barber")))
        asyncio.run(pipeline._handle(post(chat, "2", text, "https://t.me/c/71/2", "@barber")))
    finally:
        llm.parse, llm.draft_reply, llm.score_order, notify.deliver, notify.refresh = saved

    assert len(delivered) == 1 and len(parsed) == 1, "one card, one stage-2 bill"
    assert edits == [["https://t.me/c/71/1", "https://t.me/c/71/2"]], "the edit was tried"
    row = store.get_order(delivered[0])
    links = json.loads(row["links"])
    assert links == ["https://t.me/c/71/1", "https://t.me/c/71/2"], "and /last has both links"
    stored = json.loads(row["payload"])
    assert stored["source"] == chat and "posted_at" in stored, "the card's footer has its where"


def test_a_fuzzy_repost_says_which_order_and_how_close():
    """A reworded repost is folded after stage 2, and the journal keeps what it
    was folded into and the ratio it cleared — the one way to find a fold of
    two different orders."""
    norm = dedup.normalize(dict(ORDER, role="Журнальный бэкенд"))
    oid = store.insert_order(norm, ORDER, ["https://t.me/c/42/1"],
                             client=dedup.client_key("@journalclient"))
    reworded = dedup.normalize(dict(REPOST, role="Журнальный бэкенд"))
    found = dedup.match(reworded, client="@journalclient")
    assert found is not None and found[0] == oid and found[1] == "fuzzy"
    assert cfg.dedup_ratio_client <= found[2] <= 1.0, found
    assert dedup.find_duplicate(reworded, client="@journalclient") == oid, "the old name agrees"
    text_hash = dedup.fingerprint("журнальный тест, хеш")
    store.conn().execute("UPDATE orders SET text_hash = ? WHERE id = ?", (text_hash, oid))
    assert dedup.match("совсем другое", text_hash) == (oid, "hash", 1.0)
