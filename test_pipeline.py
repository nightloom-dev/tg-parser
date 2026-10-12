"""Self-check: dedup, drafted replies, the score, rendering, claim atomicity,
thread fan-out, the forum mailbox filter, and the Reddit and Hacker News readers.

    uv run python test_pipeline.py
"""

import os

# A shell that sourced a real .env for scripts/llmprobe.py carries its keys,
# providers and chains: the checks are about the defaults, whatever it says.
for _key in [k for k in os.environ if k.startswith("MODEL_")
             or k.endswith(("_BASE_URL", "_API_KEY", "_TIMEOUT"))]:
    os.environ.pop(_key)
os.environ.update(
    TG_API_ID="1", TG_API_HASH="x", TG_SESSION="",
    BOT_TOKEN="123456:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw",
    ADMIN_IDS="7", LLM_API_KEY="x", DB_PATH=":memory:",
)
# Whatever the shell says, so the default is what gets checked.
os.environ.pop("SCORE_TIERS", None)
os.environ.pop("DROP_REASONS", None)

import asyncio  # noqa: E402
import contextlib  # noqa: E402
import email.utils  # noqa: E402
import functools  # noqa: E402
import html  # noqa: E402
import json  # noqa: E402
import logging  # noqa: E402
import pathlib  # noqa: E402
import random  # noqa: E402
import re  # noqa: E402
import sqlite3  # noqa: E402
import time  # noqa: E402
from collections import Counter  # noqa: E402
from datetime import UTC, datetime  # noqa: E402
from difflib import SequenceMatcher  # noqa: E402

import httpx2  # noqa: E402
import openai  # noqa: E402

from src.tgparser.core import (  # noqa: E402
    config,
    dedup,
    llm,
    logs,
    notify,
    pipeline,
    profile,
    registry,
    store,
)
from src.tgparser.core.config import cfg  # noqa: E402
from src.tgparser.core.models import Post  # noqa: E402
from src.tgparser.delivery import telegram as bot  # noqa: E402
from src.tgparser.sources.hn import adapter as hn  # noqa: E402
from src.tgparser.sources.hn import api as hn_api  # noqa: E402
from src.tgparser.sources.hn import store as hn_store  # noqa: E402
from src.tgparser.sources.hn import threads as hn_threads  # noqa: E402
from src.tgparser.sources.mail import adapter as mail  # noqa: E402
from src.tgparser.sources.mail import store as mail_store  # noqa: E402
from src.tgparser.sources.reddit import adapter as reddit  # noqa: E402
from src.tgparser.sources.reddit import rss  # noqa: E402
from src.tgparser.sources.reddit import store as reddit_store  # noqa: E402
from src.tgparser.sources.telegram import adapter as reader  # noqa: E402
from src.tgparser.sources.telegram import store as tg_store  # noqa: E402

store.connect()
tg_store.install()
mail_store.install()
reddit_store.install()
hn_store.install()
# The spacing between requests to Reddit is real time. The tests that are about
# it set their own; everywhere else it would only be minutes of sleeping.
reddit.REQUEST_GAP = 0.0
# Scoring is on out of the box, and every check that takes an order through the
# pipeline would otherwise call the real provider with a fake key. The checks
# that are about the score switch it back on; the default itself is checked
# on the class, which this does not touch.
cfg.score_tiers = frozenset()

# The Telegram reader as the registry builds it, minus the network.
tg = reader.TelegramSource()

# Two chats, as the pipeline now names them.
CHAT = reader.source_key(-1012)


def post(source: str, external_id: str, text: str, url: str, author: str | None = None) -> Post:
    """A normalised post, the way an adapter hands one over."""
    return Post(source=source, external_id=external_id, text=text, url=url, author=author)


@contextlib.contextmanager
def other_database(path: str):
    """Point store.connect() at a file on disk for the duration of one test.

    connect() closes whatever it replaces, and what it would replace here is
    the in-memory database every other test in this file shares — so the global
    is unbound first and put back afterwards.
    """
    saved_conn, saved_path = store._db, cfg.db_path
    cfg.db_path = path
    del store._db
    try:
        store.connect()
        yield
    finally:
        store._db.close()
        cfg.db_path, store._db = saved_path, saved_conn


LEGACY_SCHEMA = """
CREATE TABLE seen (tg_id INTEGER NOT NULL, msg_id INTEGER NOT NULL,
                   at INTEGER NOT NULL, PRIMARY KEY (tg_id, msg_id));
CREATE TABLE stats (day TEXT NOT NULL, tg_id INTEGER NOT NULL, kind TEXT NOT NULL,
                    n INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (day, tg_id, kind));
"""

ORDER = {
    "role": "Backend-разработчик",
    "stack": ["Python", "FastAPI", "PostgreSQL"],
    "budget": "1500$",
    "description": "Нужно допилить REST API интернет-магазина и покрыть тестами.",
    "red_flags": ["сроки не названы"],
    "client": "@someclient",
}
# Same order, reworded the way a repost actually is.
REPOST = dict(ORDER, description="Требуется доработать REST API магазина и написать тесты.")
OTHER = {"role": "UI/UX дизайнер", "stack": ["Figma"], "description": "Редизайн лендинга клиники."}
# Reworded much harder than REPOST — ~0.68 similar, which sits between the two
# bars: it collapses only when the client handle says it is the same person.
REWORD = {"role": "Backend Python", "stack": ["FastAPI", "PostgreSQL", "Python"],
          "description": "Нужен человек на доработку REST API магазина, плюс тесты."}
# These tests share one in-memory database and the module under test is the one
# that collapses similar orders, so anything that must stay a separate order has
# to actually read like one.
BOT_ORDER = {
    "role": "Разработчик Telegram-ботов",
    "stack": ["aiogram", "ЮKassa"],
    "description": "Бот приёма платежей с админкой и выгрузкой заявок в Google Sheets.",
}
SHOP_ORDER = {
    "role": "Верстальщик",
    "stack": ["HTML", "CSS"],
    "description": "Сверстать пять статических страниц по макету в Figma, адаптив.",
}

# The two shapes that used to slip through: an ad with no code in it at all, and
# a roundup where one entry happens to name a dev-adjacent role.
BLAST = """Специалист по WhatsApp-рассылкам
1 месяц стажировочный - зп 60 тыс + премии от 10 тыс.
Ищется специалист в команду для долгосрочной WhatsApp-рассылки."""
REAL = """Нужен телеграм-бот на python с оплатой через юкассу, бюджет 40к, срок 2 недели."""
LANDING = """Нужно сверстать 5 страниц по макету из фигмы, адаптив обязателен."""


def _age(order_id: int, seconds: int) -> None:
    """Backdate one order. Scoped to a single row: the whole file shares a database."""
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


def test_join_throttle():
    assert tg_store.joins_today() == 0
    for i in range(3):
        tg_store.add_source(-500 - i, f"joined {i}", None, "live")
    # Public sources are polled, never joined, so they must not consume the quota.
    for i in range(20):
        tg_store.add_source(-900 - i, f"public {i}", f"pub{i}", "poll")
    assert tg_store.joins_today() == 3


def test_ref_parsing():
    assert reader._parse_ref("https://t.me/+AbCdEf") == ("invite", "AbCdEf")
    assert reader._parse_ref("t.me/joinchat/XyZ") == ("invite", "XyZ")
    assert reader._parse_ref("http://telegram.me/py_jobs/") == ("ref", "py_jobs")
    assert reader._parse_ref("@py_jobs") == ("ref", "py_jobs")
    assert reader._parse_ref("-1001234567890") == ("ref", "-1001234567890")


def test_peer_survives_restart():
    """The crash this guards: a bare id needs an access_hash Telethon no longer has."""
    from telethon.tl import types

    tg_store.add_source(-1004339003378, "Канал с хэшем", "hashed", "poll", access_hash=8899)
    tg_store.add_source(-4339003379, "Обычная группа", None, "poll")
    tg_store.add_source(-1004339003380, "Старая строка", "legacy", "poll")

    by_id = {s["tg_id"]: s for s in tg_store.list_sources()}

    peer = reader._peer(by_id[-1004339003378])
    assert isinstance(peer, types.InputPeerChannel)
    assert (peer.channel_id, peer.access_hash) == (4339003378, 8899)

    # Basic groups have no access_hash at all, so a missing one is not a defect.
    assert reader._peer(by_id[-4339003379]) == types.InputPeerChat(4339003379)

    # Written before the column existed: fall back to the username, not the id.
    assert reader._peer(by_id[-1004339003380]) == "legacy"

    # Re-adding it backfills the hash, and the fallback gives way to a real peer.
    tg_store.set_access_hash(-1004339003380, 4242)
    repaired = reader._peer({s["tg_id"]: s for s in tg_store.list_sources()}[-1004339003380])
    assert (repaired.channel_id, repaired.access_hash) == (4339003380, 4242)


def test_drop_needs_no_network():
    """A dead chat can no longer be resolved — that is exactly when /remove matters."""
    tg_store.add_source(-1007777777777, "Приватный клуб", None, "live")
    tg_store.add_source(-1008888888888, "Работа для Python", "py_jobs", "poll")

    for ref in ("-1008888888888", "@py_jobs", "https://t.me/py_jobs", "PY_JOBS"):
        assert reader._find_local(ref)["tg_id"] == -1008888888888, ref
    assert reader._find_local("@nope") is None

    # No client has been built here, so any network call would raise instead of pass.
    assert asyncio.run(tg.drop("-1007777777777")) == "Удалён «Приватный клуб»."
    assert reader._find_local("-1007777777777") is None


def test_tier_needs_a_quote_from_the_text():
    """A card only reaches the clean feed if the model can cite the task."""
    quoted = {"reject": None, "dev_evidence": "телеграм-бот на python с оплатой через юкассу"}
    assert llm.tier(quoted, REAL) == "a"

    # Nothing buildable to cite: the model either invents a quote or returns none.
    assert llm.tier({"reject": None, "dev_evidence": None}, BLAST) == "b"
    assert llm.tier({"reject": None, "dev_evidence": "разработка бота"}, BLAST) == "b", \
        "a quote that is not in the message must not pass"

    # Whitespace and case differ between the message and the quote all the time.
    assert llm.tier({"reject": None, "dev_evidence": "Телеграм-бот   НА Python"}, REAL) == "a"
    # So does punctuation: a model copies "телеграм-бот" with a non-breaking
    # hyphen, or drops the markdown around a phrase. The words are still there.
    assert llm.tier({"reject": None, "dev_evidence": "**телеграм‑бот на python**"}, REAL) == "a"

    # A stated reason outranks any quote — that is the digest and vacancy case.
    assert llm.tier({"reject": "digest", "dev_evidence": "веб-дизайнер"}, REAL) == "b"
    assert llm.tier({"reject": "vacancy", "dev_evidence": "телеграм-бот на python"}, REAL) == "v", \
        "a staff vacancy is a feed of its own, quote or not"
    assert llm.tier(
        {"reject": "nonsense", "dev_evidence": "телеграм-бот на python"}, REAL
    ) == "a", "an unknown reason is not a reason"


def test_where_a_post_was_made_is_no_evidence_it_is_an_order():
    """Every post from a board carries the board's line, and "n8n work" is in
    all of them. Quoted as dev_evidence it passed the tier-A check on anything,
    so the model is shown it and the check is not."""
    sent = []

    async def fake_json_call(model, system, user, check=None):
        sent.append(user)
        return {"is_order": True, "reject": None, "dev_evidence": "hire for n8n work",
                "stack": {"backend": ["Django"]}, "red_flags": "срок вчера"}

    saved = llm._json_call, cfg.context_size
    llm._json_call = fake_json_call
    try:
        about = mail.FORUMS[0].about
        assert "hire for n8n work" in about, "the quote below really is the board's line"
        data = asyncio.run(llm.parse((), "Need help with my business, DM me", about))
        assert sent[0].startswith(f"POSTED IN: {about}\n\n"), "the model is told where"
        assert data["tier"] == "b", "and a quote of it is not a quote of the order"
        assert data["red_flags"] == ["срок вчера"] and len(data["stack"]) == 1, \
            "lists of strings from here on, or the card raises on every retry"
        bot.render(data, [])

        cfg.context_size = 0
        asyncio.run(llm.parse(("earlier message",), "Нужен бот на aiogram"))
        assert "earlier message" not in sent[1], "CONTEXT_SIZE=0 is none, not all of it"
        assert "POSTED IN" not in sent[1], "nothing to say where, nothing said"
    finally:
        llm._json_call, cfg.context_size = saved


def test_a_reason_outweighs_is_order_false():
    """The prompt keeps is_order true for anything that fails the criteria, so
    a model that answers false and a reason at once has still named one. Read
    as "no offer of work at all", a vacancy answered that way lost its card."""
    answer = {}

    async def fake_json_call(model, system, user, check=None):
        return dict(answer)

    def parsed(**fields) -> dict | None:
        answer.clear()
        answer.update(fields)
        return asyncio.run(llm.parse((), "Tech Lead, process automation\nAcme\nRemote"))

    saved = llm._json_call
    llm._json_call = fake_json_call
    try:
        vacancy = parsed(is_order=False, reject="vacancy", title="Техлид по автоматизации")
        assert vacancy is not None and vacancy["tier"] == "v", vacancy
        assert pipeline.stage_2_outcome(vacancy) == ("order", "vacancy")
        assert pipeline.stage_2_outcome(parsed(is_order="false", reject="digest")) == \
            ("rejected", "digest"), "turned away for its reason, not as no offer of work"
        assert parsed(is_order=False, reject=None) is None
        assert parsed(is_order=False, reject="Vacancy") is None, "not a reason it knows"
        assert parsed(is_order=False, reject=None, dev_evidence="process automation") is None, \
            "a quote is no reason: a question names the technology it asks about too"
    finally:
        llm._json_call = saved


def test_junk_is_never_delivered():
    """Self-promo, ads and non-dev roles are counted but never sent anywhere.
    A doubtful card is left only for an order with no quote; a staff vacancy
    goes on, to the vacancies' own feed."""
    sent = []
    orig_parse, orig_publish = llm.parse, pipeline._publish

    async def fake_parse(context, candidate, about=""):
        reason = candidate.removeprefix("причина:").strip() or None
        return dict(ORDER, tier="b", reject=reason, is_order=True)

    async def fake_publish(payload, post, text_hash):
        sent.append(payload["reject"])

    llm.parse, pipeline._publish = fake_parse, fake_publish
    try:
        for reason in ("self_promo", "not_dev", "no_task", "vacancy", None):
            # A real text, because dedup now hashes it before anything else runs.
            asyncio.run(pipeline._handle(
                post(reader.source_key(-1009), f"r{reason}", f"причина:{reason or ''}", "l")
            ))
    finally:
        llm.parse, pipeline._publish = orig_parse, orig_publish

    assert sent == ["vacancy", None], f"only a vacancy and an unquoted order pass, got {sent}"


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


def test_draft_reply_rides_along_with_the_order():
    """A new order gets a first message to the client, stored with the card."""
    sent = []

    async def fake_parse(context, candidate, about=""):
        return dict(SHOP_ORDER, tier="a", reject=None, is_order=True, client="@shop")

    async def fake_draft(payload, text):
        assert "Верстальщик" in json.dumps(payload, ensure_ascii=False), "fields reach the model"
        assert text == LANDING, "and so does the client's own wording"
        return "Привет! Увидел задачу на вёрстку пяти страниц по макету — это к нам."

    async def fake_deliver(order_id, payload, links):
        sent.append((order_id, payload))

    saved = llm.parse, llm.draft_reply, notify.deliver
    llm.parse, llm.draft_reply, notify.deliver = fake_parse, fake_draft, fake_deliver
    try:
        asyncio.run(pipeline._handle(
            post(reader.source_key(-1013), "1", LANDING, "https://t.me/c/2/1", "@shop")
        ))
    finally:
        llm.parse, llm.draft_reply, notify.deliver = saved

    assert len(sent) == 1
    order_id, payload = sent[0]
    assert payload["reply"].startswith("Привет! Увидел задачу на вёрстку")
    stored = json.loads(store.get_order(order_id)["payload"])
    assert stored["reply"] == payload["reply"], "a restart must not lose the draft"
    today = store.day()
    assert store.stats_between(today, today)[reader.source_key(-1013)]["replies"] == 1

    # The card carries a button, not the draft: a bound topic is read by a whole
    # team and only one of them writes to the client.
    keyboard = bot._keyboard(order_id, payload, [])
    assert keyboard.inline_keyboard[0][-1].callback_data == f"reply:{order_id}"
    bare = bot._keyboard(order_id, dict(payload, reply=None), []).inline_keyboard
    assert [[b.callback_data for b in row] for row in bare] == [[f"pitch:{order_id}:1"]], \
        "no draft, no button — «Отписал» is all that is left"
    assert "Привет" not in bot.render(payload, ["https://t.me/c/2/1"])


def test_draft_is_only_drafted_for_the_configured_tiers():
    """Doubtful cards are the bulk of the feed. Drafting for them by default
    would double the bill for orders nobody is going to answer."""
    assert cfg.reply_tiers == frozenset({"a"}), "clean orders only, out of the box"
    drafted = []

    async def fake_parse(context, candidate, about=""):
        return dict(OTHER, tier="b", reject=None, is_order=True, client="@hr")

    async def fake_draft(payload, text):
        drafted.append(text)
        return "не должно случиться"

    saved = llm.parse, llm.draft_reply, notify.deliver
    llm.parse, llm.draft_reply = fake_parse, fake_draft

    async def fake_deliver(order_id, payload, links):
        assert "reply" not in payload

    notify.deliver = fake_deliver
    try:
        asyncio.run(pipeline._handle(
            post(reader.source_key(-1014), "1", "Нужен редизайн, детали в личку.",
                 "https://t.me/c/3/1", "@hr")
        ))
    finally:
        llm.parse, llm.draft_reply, notify.deliver = saved
    assert drafted == [], "tier b is outside REPLY_TIERS by default"


def test_draft_reply_fills_the_template_from_the_order():
    """Every draft keeps the operators' template and fills its slots from this
    order: the client's name, a detail from the post, a portfolio project when
    one is close. What goes over the wire is the product here, so it is worth
    pinning down."""
    seen = {}
    body = {"reply": "Hi there! I'm Artem from Nightloom Development. " + "и так далее. " * 300}

    def responder(*_):
        class Fake:
            class chat:
                class completions:
                    @staticmethod
                    async def create(model, messages, **kw):
                        seen.update(model=model, system=messages[0]["content"],
                                    user=messages[1]["content"])
                        return type("R", (), {"choices": [type("C", (), {
                            "message": type("M", (), {
                                "content": json.dumps(body, ensure_ascii=False)})})]})
        return Fake

    orig = llm.client
    llm.client = responder
    try:
        with profile_dir("# Кто мы\nБоты.", "## Бот записи\nЧто: запись и оплата\n"
                         "<!-- заметка для себя -->"):
            draft = asyncio.run(llm.draft_reply(ORDER, REAL))
        assert len(draft) == cfg.reply_max_chars, "a draft nobody will read is trimmed"
        assert seen["model"] == cfg.model_reply
        system = seen["system"]
        assert llm.REPLY_TEMPLATE in system, "the operators' template reaches the model whole"
        for fixed in ("I'm Artem from Nightloom Development, a team of four developers",
                      "The first piece is fixed-price, so you can judge the work before the rest.",
                      "Artem · nightloom-dev.com"):
            assert fixed in system, f"the fixed text is in the template ({fixed})"
        assert "word for word" in system, "and the model is told to keep it"
        assert "## Бот записи" in system, "a project it may mention comes from portfolio.md"
        assert "заметка для себя" not in system, "and the file's notes stay out"
        assert "Never ask what" in system, "no asking what the post already answers"
        assert str(cfg.reply_max_chars) in system
        assert REAL in seen["user"], "the client's own wording, where the detail is"
        assert "FastAPI" in seen["user"], "and the parsed fields"
        assert "@someclient" in seen["user"], "and who to greet"

        with profile_dir("# Кто мы\nБоты."):
            asyncio.run(llm.draft_reply(ORDER, REAL))
        assert "leave the optional line out" in seen["system"], \
            "no portfolio, no project to mention: the draft is still written"

        # The detail the reply picks up can sit anywhere in a long brief, so
        # the model sees the same window stage 2 reads, not a 2000-character cut.
        brief = "Нужно мобильное приложение доставки. " + "Подробности требований. " * 130
        assert len(brief) > 3000
        asyncio.run(llm.draft_reply(ORDER, brief))
        assert brief in seen["user"], "a long brief reaches the model whole"

        body["reply"] = "   "
        assert asyncio.run(llm.draft_reply(ORDER, REAL)) is None, "an empty draft is no draft"
    finally:
        llm.client = orig
        llm._gates.clear()


def test_draft_reply_never_holds_up_the_card():
    """Delivery waits on the draft, so a provider that hangs must lose the race,
    not the order."""
    async def hang(model, messages, **kw):
        await asyncio.sleep(5)

    class Stuck:
        class chat:
            class completions:
                create = staticmethod(hang)

    orig_client, orig_timeout = llm.client, cfg.reply_timeout
    llm.client, cfg.reply_timeout = lambda *_: Stuck, 0.05
    try:
        assert asyncio.run(llm.draft_reply(ORDER, REAL)) is None
    finally:
        llm.client, cfg.reply_timeout = orig_client, orig_timeout
        llm._gates.clear()


def test_draft_button_delivers_to_whoever_taps_it():
    """A whole team reads a bound topic, so the draft is pulled, not pushed.

    Routed through the real dispatcher: the filter, the callback data and the
    three answers are the part that only breaks in production otherwise.
    """
    from datetime import datetime

    from aiogram import Bot
    from aiogram.exceptions import TelegramForbiddenError
    from aiogram.types import CallbackQuery, Chat, Message, Update, User

    order_id = store.insert_order(
        "draft fixture", {"role": "Верстальщик", "reply": "Привет!"}, ["l"]
    )
    sent, answers = [], []

    class FakeBot(Bot):
        async def send_message(self, chat_id, text, **kw):
            if chat_id == 999:  # never pressed /start, so the bot cannot write first
                raise TelegramForbiddenError(method=None, message="bot was blocked")
            sent.append((chat_id, text))

        async def __call__(self, method, request_timeout=None):
            answers.append(getattr(method, "text", None))  # answerCallbackQuery
            return True

    fake = FakeBot(token=os.environ["BOT_TOKEN"])

    def tap(user_id: int, data: str) -> Update:
        user = User(id=user_id, is_bot=False, first_name="Ops")
        chat = Chat(id=-1005555555555, type="supergroup")
        return Update(update_id=1, callback_query=CallbackQuery(
            id="1", from_user=user, chat_instance="ci", data=data,
            message=Message(message_id=9, date=datetime.now(), chat=chat, from_user=user),
        ))

    async def taps():
        for update in (tap(7, f"reply:{order_id}"), tap(999, f"reply:{order_id}"),
                       tap(7, "reply:424242")):
            await bot.dp.feed_update(fake, update)
        await fake.session.close()

    real, bot.bot = bot.bot, fake
    try:
        asyncio.run(taps())
    finally:
        bot.bot = real

    assert len(sent) == 1 and sent[0][0] == 7, "the draft goes to the one who asked, in DM"
    assert "<pre>Привет!</pre>" in sent[0][1]
    assert answers[0] == "Черновик в личке."
    assert "/start" in answers[1], "a team member who never started the bot is told why"
    assert "не найден" in answers[2], "a pruned order fails politely, not with a traceback"


def test_a_pitch_is_counted_once_under_the_order_s_feed_and_day():
    """«Отписал» is what /stats reads to say where the orders we went for came
    from: one per order, on the day the order did, and taken back whole."""
    feed, today = "telegram:-1009090", store.day()
    order_id = store.insert_order("pitch fixture", dict(ORDER, source=feed), ["l"])
    mark = {"by": 5, "name": "Ops", "at": store.now()}

    def count(on: str = today) -> int:
        return store.stats_between(on, on).get(feed, {}).get("pitched", 0)

    assert store.pitch(order_id, mark) is True and count() == 1
    assert store.pitched(order_id) == dict(mark, source=feed, day=today), \
        "the mark keeps where it was counted"
    assert store.pitch(order_id, dict(mark, by=6)) is False and count() == 1, \
        "a second mark is not a second order written to"
    assert store.pitched(order_id)["by"] == 5, "and does not take the first one's place"
    store.update_payload(order_id, dict(ORDER, source=feed, score={"n": 4}))
    assert store.pitched(order_id)["by"] == 5, "a score landing does not wipe a person's mark"
    # What the day would be worked out as now no longer matters: a mark is
    # taken back off the row it went into.
    store.conn().execute("UPDATE orders SET created_at = ? WHERE id = ?",
                         (store.now() - 5 * 86400, order_id))
    store.conn().commit()
    assert store.pitch(order_id, None) is True and count() == 0 and store.pitched(order_id) is None
    assert feed not in store.stats_between(store.day(-5), store.day(-5)), "no -1 anywhere else"
    assert store.pitch(order_id, None) is False and count() == 0, "nothing to take back twice"
    assert store.pitch(10**9, mark) is None, "a pruned order is said to be gone"

    # Filed on the order's day, not the tap's: an order from the 1st written to
    # on the 2nd is still one of the 1st's — and taking it back finds it there.
    old = store.insert_order("pitch fixture old", dict(OTHER, source=feed), ["l"])
    store.conn().execute("UPDATE orders SET created_at = ? WHERE id = ?",
                         (store.now() - 3 * 86400, old))
    store.conn().commit()
    assert store.pitch(old, mark) is True
    assert count(store.day(-3)) == 1 and count() == 0, "counted where the order is"
    assert store.pitch(old, None) is True and count(store.day(-3)) == 0

    nowhere = store.insert_order("pitch fixture no feed", dict(BOT_ORDER), ["l"])
    assert store.pitch(nowhere, mark) is True and store.pitched(nowhere)["by"] == 5, \
        "an order from before the payload named its feed still takes the mark"
    assert store.pitch(nowhere, None) is True, "and gives it back"
    store.conn().execute("DELETE FROM stats WHERE source = ?", (feed,))
    store.conn().commit()


def test_pitch_button_marks_every_copy_and_answers_whoever_taps_it():
    """Routed through the real dispatcher, like the draft: the filter, the
    callback data, the answers and the edits of every copy of the card."""
    from datetime import datetime

    from aiogram import Bot
    from aiogram.types import CallbackQuery, Chat, Message, Update, User

    feed, today = "reddit:pitchtest", store.day()
    order_id = store.insert_order(
        "pitch button fixture", dict(SHOP_ORDER, source=feed), ["https://t.me/c/2/9"]
    )
    group = -1005555555555
    store.record_delivery(order_id, group, 7, 77)
    store.record_delivery(order_id, 4242, 0, 78)
    edits, answers = [], []

    class FakeBot(Bot):
        async def edit_message_text(self, text, chat_id=None, message_id=None, **kw):
            edits.append((chat_id, message_id, text, kw["reply_markup"].inline_keyboard[-1][0]))

        async def __call__(self, method, request_timeout=None):
            answers.append((method.text, bool(method.show_alert)))  # answerCallbackQuery
            return True

    fake = FakeBot(token=os.environ["BOT_TOKEN"])

    def tap(user_id: int, data: str, message_id: int = 77) -> Update:
        user = User(id=user_id, is_bot=False, first_name=f"Ops{user_id}")
        return Update(update_id=1, callback_query=CallbackQuery(
            id="1", from_user=user, chat_instance="ci", data=data,
            message=Message(message_id=message_id, date=datetime.now(),
                            chat=Chat(id=group, type="supergroup"), from_user=user),
        ))

    def count() -> int:
        return store.stats_between(today, today).get(feed, {}).get("pitched", 0)

    async def feed_one(update: Update) -> set[tuple[int, int]]:
        """The copies the tap redrew."""
        edits.clear()
        await bot.dp.feed_update(fake, update)
        return {(c, m) for c, m, *_ in edits}

    every = {(group, 77), (4242, 78)}
    mark, take_back = f"pitch:{order_id}:1", f"pitch:{order_id}:0"

    async def taps():
        assert await feed_one(tap(5, mark)) == every, \
            "every copy of the card is redrawn, the tapped one once"
        text, alert = answers[-1]
        assert text.startswith("Отмечено") and "ещё раз" in text and not alert, \
            "a toast, and how to take it back"
        assert count() == 1
        assert all("📨 Отписано: Ops5" in text and button.callback_data == take_back
                   for *_, text, button in edits)

        # A copy drawn before the mark — one /last drew — still offers to mark.
        assert await feed_one(tap(5, mark, message_id=99)) == {(group, 99)}, \
            "an out-of-date copy is brought up to date, alone"
        assert "Уже отмечено" in answers[-1][0] and count() == 1, \
            "and a tap on it is no tap taking the mark back"

        for data in (mark, take_back):
            assert await feed_one(tap(6, data)) == {(group, 77)}
            text, alert = answers[-1]
            assert alert and "Ops5" in text, "a teammate is told who already wrote"
            assert count() == 1, "and takes nothing back"

        # A repost redraws the card from the store, mark and all, whatever the
        # caller had in hand.
        edits.clear()
        await bot.refresh(order_id, {}, [])
        assert {(c, m) for c, m, *_ in edits} == every
        assert all("📨 Отписано: Ops5" in text and "Верстальщик" in text
                   for *_, text, _ in edits)

        assert await feed_one(tap(5, take_back, message_id=99)) == every | {(group, 99)}, \
            "a copy /last drew is redrawn too, though no delivery row knows it"
        assert answers[-1] == ("Отметка снята.", False) and count() == 0
        assert all("Отписано" not in text and button.callback_data == mark
                   for *_, text, button in edits)
        assert await feed_one(tap(5, take_back)) == {(group, 77)}
        assert "Отметки уже нет" in answers[-1][0] and count() == 0, "a double tap undoes nothing"

        await feed_one(tap(5, mark))
        await feed_one(tap(7, take_back))
        text, alert = answers[-1]
        assert alert and "Ops5" in text and count() == 0, \
            "an admin may take back anybody's mark, and hears whose it was"

        for data in ("pitch:424242424:1", "pitch:²:1", f"pitch:{order_id}"):
            await feed_one(tap(5, data))
            assert "не найден" in answers[-1][0] and answers[-1][1], data
        await fake.session.close()

    real, bot.bot = bot.bot, fake
    try:
        asyncio.run(taps())
    finally:
        bot.bot = real
        store.conn().execute("DELETE FROM stats WHERE source = ?", (feed,))
        store.conn().commit()


def test_a_card_marked_while_its_copies_go_out_is_redrawn():
    """The topic copy goes first; somebody marks it there while the DMs are
    still on their way. Those went out unmarked, and the tap's redraw knew
    only the copies sent by then."""
    from aiogram import Bot

    order_id = store.insert_order("pitch race fixture", dict(OTHER, source="reddit:race"), ["l"])
    edits = []

    class FakeBot(Bot):
        async def edit_message_text(self, text, chat_id=None, message_id=None, **kw):
            edits.append((chat_id, message_id, text))

    async def send(chat_id, thread_id, text, markup=None, silent=False):
        if chat_id == -1001:
            store.pitch(order_id, {"by": 5, "name": "Ops", "at": store.now()})
        return type("Sent", (), {"message_id": chat_id + 1000})()

    fake = FakeBot(token=os.environ["BOT_TOKEN"])
    saved = bot.bot, bot._send, bot._destinations, cfg.dry_run
    bot.bot, bot._send, cfg.dry_run = fake, send, False
    bot._destinations = lambda tier="a": [(-1001, 3), (4242, 0)]
    try:
        asyncio.run(bot.deliver(order_id, dict(OTHER, source="reddit:race"), ["l"]))
        asyncio.run(fake.session.close())
    finally:
        bot.bot, bot._send, bot._destinations, cfg.dry_run = saved
        store.conn().execute("DELETE FROM stats WHERE source = 'reddit:race'")
        store.conn().commit()
    assert {(c, m) for c, m, _ in edits} == {(-1001, -1), (4242, 5242)}, edits
    assert all("📨 Отписано: Ops" in text for *_, text in edits), "every copy shows the mark"


def test_orders_from_before_the_mark_take_one():
    """A database whose orders table never had the column gets it on start."""
    import sqlite3
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        path = f"{tmp}/old.db"
        old = sqlite3.connect(path)
        old.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY AUTOINCREMENT, norm TEXT NOT NULL,"
                    " payload TEXT NOT NULL, links TEXT NOT NULL, created_at INTEGER NOT NULL,"
                    " text_hash TEXT, client TEXT, text TEXT)")
        old.execute("INSERT INTO orders (norm, payload, links, created_at) VALUES (?,?,?,?)",
                    ("n", json.dumps({"source": "reddit:old"}), "[]", store.now()))
        old.commit()
        old.close()
        with other_database(path):
            assert store.last_orders(1)[0]["pitched"] is None
            assert store.pitch(1, {"by": 5, "name": "Ops", "at": store.now()}) is True
            today = store.day()
            assert store.stats_between(today, today)["reddit:old"]["pitched"] == 1


def test_every_platform_names_whom_a_block_would_block():
    """«Блок» is keyed by whoever wrote the post as its platform tells people
    apart — never by the name on the card, which two people can share and a
    bot changes at will."""
    import types as _types

    chat = {"tg_id": -1001234}

    def sent(sender):
        return _types.SimpleNamespace(sender_id=sender)

    assert reader._sender_id(chat, sent(4242)) == "4242"
    assert reader._sender_id(chat, sent(-1001234)) is None, \
        "a channel's own post: blocking the chat itself is /remove"
    assert reader._sender_id(chat, sent(None)) is None and reader._sender_id(chat, object()) is None
    assert Post(source="telegram:-1001234", external_id="1", text="x", url="l",
                author="@spam", author_id="4242").author_key == "telegram:4242", \
        "one key across every chat of the platform"
    assert post("telegram:-1", "1", "x", "l", "@spam").author_key is None, "a name alone is no key"

    entry = rss.parse(FEED)[0]
    assert reddit.normalize(entry).author_key == "reddit:someclient"
    assert reddit.normalize(dict(entry, author="/u/SomeClient")).author_key == "reddit:someclient", \
        "reddit's names are case-insensitive"
    assert reddit.normalize(dict(entry, author="/u/[deleted]")).author_key is None, \
        "a deleted account is everybody's"

    assert hn.normalize(HN_ORDER, HN_FREELANCER, HN_STORY["title"]).author_key == "hn:fnmnlmusic"

    assert mail.examine(letter())[2][0].author_key == "mail:n8n/acme_ops"
    assert mail.examine(letter(x_discourse_sender="ACME_Ops"))[2][0].author_key == "mail:n8n/acme_ops"
    assert mail.examine(letter(x_discourse_sender=None))[2][0].author_key is None


def test_a_blocked_author_is_never_read():
    """A blocked author's posts stop at the door — claimed, so they are not
    offered again, counted and journalled, never queued. One queued before the
    block never reaches stage 2. Everybody else is read as before, and an order
    remembers whose post it was, for the card's «Блок»."""
    feed = "blocktest:feed"
    spam_key, client_key = "blocktest:666", "blocktest:777"
    asked: list[str] = []

    def by(ext: str, author_id: str | None, text: str | None = None) -> Post:
        return Post(source=feed, external_id=ext, text=text or f"нужен {gibberish(sum(map(ord, ext)))}",
                    url=f"https://t.me/c/77/{ext}", author=f"@{author_id or 'anon'}",
                    author_id=author_id)

    async def create(**kw):
        if kw["messages"][0]["content"] != llm.CLASSIFY_PROMPT:
            asked.append(kw["messages"][1]["content"])
        return judge(kw)

    def counted(kind: str) -> int:
        today = store.day()
        return store.stats_between(today, today).get(feed, {}).get(kind, 0)

    early = by("early", "666", "нужен бот-спамер " + gibberish(401))
    sent, refreshed = [], []

    async def go():
        drain()
        assert await pipeline.sink(early), "queued before anybody blocked its author"
        mark = {"name": "@666", "by": 7, "by_name": "Admin", "at": store.now(), "order_id": None}
        assert store.block(spam_key, mark) is True
        assert store.block(spam_key, dict(mark, by=8)) is False and \
            store.blocked(spam_key)["by"] == 7, "a second block does not take the first one's place"
        assert store.blocked(None) is None, "no author, no block"

        assert await pipeline.sink(by("late", "666")) is True, "new to the ledger"
        assert await pipeline.sink(by("late", "666")) is False, "and never offered again"
        assert [row["external_id"] for row in queued(feed)] == ["early"], "never queued"
        assert await pipeline.sink(by("client", "777"))
        assert await pipeline.sink(by("nobody", None)), "a post nobody can be told apart by is read"

        worker = asyncio.create_task(pipeline.run())
        await _settle(lambda: not queued(feed))
        await _restart(worker)

    with provider(create), quick_pipeline(), wired(sent, refreshed):
        asyncio.run(go())
    try:
        late = journalled(feed, "late")
        assert (late["outcome"], late["note"]) == ("blocked", spam_key), "at the door"
        assert (journalled(feed, "early")["outcome"], journalled(feed, "early")["note"]) == \
            ("blocked", spam_key), "and the queued one when its turn came, alike"
        assert not any("бот-спамер" in text for text in asked), "stage 2 is never billed for it"
        assert counted("blocked") == 2 and counted("seen") == 3, \
            "blocked at the door is no post read; one queued before the block was"
        assert journalled(feed, "client")["outcome"] == "order"
        assert len(sent) == 2, "the client's order and the anonymous one, nothing of the bot's"
        orders = {json.loads(store.get_order(i)["payload"]).get("author", {}).get("key"): i
                  for i in sent}
        assert set(orders) == {client_key, None}, "an order remembers whose post it was"
        assert json.loads(store.get_order(orders[client_key])["payload"])["author"] == \
            {"key": client_key, "name": "@777"}
        assert store.orders_by(client_key) == [orders[client_key]]

        assert store.block(spam_key, None) is True and store.block(spam_key, None) is False
        assert asyncio.run(pipeline.sink(by("after", "666"))), "a lifted block reads them again"
        assert [row["external_id"] for row in queued(feed)] == ["after"]
    finally:
        drain()
        store.block(spam_key, None)
        store.conn().execute("DELETE FROM stats WHERE source = ?", (feed,))
        store.conn().commit()


def test_a_block_lands_on_posts_already_on_their_way_through_stage_2():
    """A bot's burst: eight copies past stage 1 together, five being read and
    three waiting for a slot, when the admin blocks it on the first card. None
    becomes a card or a link on one, and the three waiting are never billed."""
    feed, key = "blockrace:feed", "blockrace:666"
    started, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def parse(context, text, about=""):
        calls.append(text)
        if len(calls) == 5:
            started.set()
        await release.wait()
        return {"is_order": True, "reject": None, "tier": "a", "title": f"Спам {text}",
                "stack": ["django"], "description": f"нужен сайт {text}"}

    sent = []

    async def go():
        posts = [Post(source=feed, external_id=str(i), text=f"спам {gibberish(500 + i)}",
                      url=f"https://t.me/c/88/{i}", author="@bot", author_id="666")
                 for i in range(8)]
        tasks = [asyncio.create_task(pipeline._handle(p)) for p in posts]
        await asyncio.wait_for(started.wait(), 5)
        store.block(key, {"name": "@bot", "by": 7, "at": store.now()})
        release.set()
        await asyncio.gather(*tasks)
        return posts

    # A semaphore that had to make somebody wait belongs to that loop for good,
    # and every check runs in a loop of its own.
    saved = llm.parse, pipeline._parse_slots
    llm.parse, pipeline._parse_slots = parse, asyncio.Semaphore(5)
    try:
        with wired(sent):
            posts = asyncio.run(go())
        assert sent == [] and store.orders_by(key) == [], "no card, no order"
        assert len(calls) == 5, "the three still waiting for a slot are never read"
        assert {journalled(feed, p.external_id)["outcome"] for p in posts} == {"blocked"}
        today = store.day()
        assert store.stats_between(today, today)[feed]["blocked"] == 8
    finally:
        llm.parse, pipeline._parse_slots = saved
        store.block(key, None)
        store.conn().execute("DELETE FROM stats WHERE source = ?", (feed,))
        store.conn().commit()


def test_stage_2_cannot_choose_whom_a_block_blocks():
    """The author is the post's, always: an answer that brings an `author` of
    its own — a prompt injected into the post — must not put an arbitrary
    account behind an admin's tap."""
    feed = "blockinject:feed"
    injected = {"key": "telegram:12345", "name": "@victim"}

    async def parse(context, text, about=""):
        return {"is_order": True, "reject": None, "tier": "a", "title": f"Заказ {text}",
                "stack": [], "description": f"нужен {text}", "author": injected}

    sent = []
    saved = llm.parse
    llm.parse = parse
    try:
        with wired(sent):
            asyncio.run(pipeline._handle(Post(
                source=feed, external_id="anon", text=gibberish(601), url="https://t.me/c/89/1")))
            asyncio.run(pipeline._handle(Post(
                source=feed, external_id="own", text=gibberish(602), url="https://t.me/c/89/2",
                author="@client", author_id="777")))
        authors = [json.loads(store.get_order(i)["payload"]).get("author") for i in sent]
        assert authors == [None, {"key": "blockinject:777", "name": "@client"}], authors
        assert store.orders_by(injected["key"]) == []
    finally:
        llm.parse = saved


def test_a_blocked_author_s_card_takes_no_reposts():
    """A bot that copied a real order got the card; once it is blocked, the
    client posting the same order is a card of its own, not a link on the
    bot's."""
    key = "reddit:copycat"
    norm = dedup.normalize({"role": "Копирайтер блоков", "description": gibberish(700, 20)})
    text_hash = dedup.fingerprint("заказ, который бот скопировал слово в слово")
    stolen = store.insert_order(norm, dict(SHOP_ORDER, author={"key": key, "name": "u/copycat"}),
                                ["l"], text_hash)
    assert dedup.match(norm, text_hash) == (stolen, "hash", 1.0)
    store.block(key, {"name": "u/copycat", "by": 7, "at": store.now()})
    try:
        assert store.order_by_hash(text_hash, cfg.dedup_window) is None
        assert dedup.match(norm, text_hash) is None, "neither the hash nor the fuzzy match"
        assert stolen not in [r["id"] for r in store.recent_orders(cfg.dedup_window)]
    finally:
        store.block(key, None)
    assert dedup.match(norm, text_hash) == (stolen, "hash", 1.0), "lifted, it is a card again"
    assert store.order_by_hash(text_hash, cfg.dedup_window) == stolen
    # Out of every later check's way.
    store.conn().execute("UPDATE orders SET text_hash = NULL, norm = 'x' WHERE id = ?", (stolen,))
    store.conn().commit()


def test_a_card_offers_a_block_only_when_it_knows_whom():
    author = {"key": "telegram:4242", "name": "@spam"}
    last = bot._keyboard(42, dict(ORDER, author=author), []).inline_keyboard[-1]
    assert [(b.text, b.callback_data) for b in last] == \
        [("📨 Отписал", "pitch:42:1"), ("🚫 Блок", "ban:42:1")], "next to «Отписал»"
    at = int(datetime(2026, 10, 1, 14, 32, tzinfo=config.tz()).timestamp())
    ban = {"by": 7, "by_name": "Admin <A>", "at": at}
    lifted = bot._keyboard(42, dict(ORDER, author=author), [], None, ban).inline_keyboard[-1]
    assert (lifted[-1].text, lifted[-1].callback_data) == ("🔓 Разблокировать", "ban:42:0"), \
        "a blocked author's card offers to lift it"
    for nobody in (ORDER, dict(ORDER, author={"key": "no-platform"}), dict(ORDER, author="@x")):
        assert len(bot._keyboard(42, nobody, []).inline_keyboard[-1]) == 1, \
            "nobody to block on an order that does not know its author"

    text = bot.render(dict(ORDER, author=author), [], {"by": 5, "name": "Ops", "at": at}, ban)
    assert text.split("\n")[-2:] == [
        "📨 Отписано: Ops · 01.10 14:32",
        "🚫 Автор в блоке: заблокировал(а) Admin &lt;A&gt; · 01.10 14:32",
    ], "who blocked, escaped, under who wrote"
    assert "в блоке" not in bot.render(dict(ORDER, author=author), []), "nothing without a block"
    reposted = bot.render(ORDER, [f"https://t.me/c/{i}/1" for i in range(200)], None, ban)
    assert len(reposted) <= 4096 and "🚫 Автор в блоке" in reposted, \
        "a long run of reposts costs links before it costs the block"


def test_block_button_blocks_the_author_and_marks_every_card():
    """Routed through the real dispatcher, like «Отписал»: admins only, every
    card of the author's redrawn, and the same button lifts it."""
    from aiogram import Bot
    from aiogram.exceptions import TelegramBadRequest
    from aiogram.types import CallbackQuery, Chat, Message, Update, User

    feed, key = "reddit:blocktest", "reddit:spambot"
    author = {"key": key, "name": "u/SpamBot"}
    first = store.insert_order("block button one", dict(SHOP_ORDER, source=feed, author=author),
                               ["https://t.me/c/2/19"])
    second = store.insert_order("block button two", dict(OTHER, source=feed, author=author), ["l"])
    nobody = store.insert_order("block button nobody", dict(BOT_ORDER, source=feed), ["l"])
    group = -1005555555556
    store.record_delivery(first, group, 7, 177)
    store.record_delivery(first, 4242, 0, 178)
    store.record_delivery(second, group, 7, 179)
    edits, answers = [], []
    late = {"answer": False}

    class FakeBot(Bot):
        async def edit_message_text(self, text, chat_id=None, message_id=None, **kw):
            edits.append((chat_id, message_id, text, kw["reply_markup"].inline_keyboard[-1]))

        async def __call__(self, method, request_timeout=None):
            if late["answer"]:
                # A tap made while the bot was restarting, answered after.
                raise TelegramBadRequest(method=method, message="Bad Request: query is too old")
            answers.append((method.text, bool(method.show_alert)))  # answerCallbackQuery
            return True

    fake = FakeBot(token=os.environ["BOT_TOKEN"])

    def tap(user_id: int, data: str, message_id: int = 177) -> Update:
        user = User(id=user_id, is_bot=False, first_name=f"Ops{user_id}")
        return Update(update_id=1, callback_query=CallbackQuery(
            id="1", from_user=user, chat_instance="ci", data=data,
            message=Message(message_id=message_id, date=datetime.now(),
                            chat=Chat(id=group, type="supergroup"), from_user=user),
        ))

    async def feed_one(update: Update) -> set[tuple[int, int]]:
        edits.clear()
        await bot.dp.feed_update(fake, update)
        return {(c, m) for c, m, *_ in edits}

    every = {(group, 177), (4242, 178), (group, 179)}
    block, lift = f"ban:{first}:1", f"ban:{first}:0"

    async def taps():
        assert await feed_one(tap(5, block)) == set()
        assert "только админы" in answers[-1][0] and answers[-1][1], "a stranger is told why"
        assert store.blocked(key) is None, "and blocks nobody"

        assert await feed_one(tap(7, block)) == every, \
            "every card of the author's still on disk is redrawn, not only this order's"
        text, alert = answers[-1]
        assert text.startswith("u/SpamBot в блоке") and "Разблокировать" in text and not alert
        assert len(text) <= 200, "within what Telegram takes in an answer"
        assert store.blocked(key)["by"] == 7 and store.blocked(key)["order_id"] == first
        assert all("🚫 Автор в блоке: заблокировал(а) Ops7" in text for *_, text, _ in edits)
        assert {row[-1].callback_data for *_, row in edits} == {f"ban:{first}:0", f"ban:{second}:0"}
        assert all(row[0].callback_data.startswith("pitch:") for *_, row in edits), \
            "«Отписал» stays where it was"

        assert await feed_one(tap(7, block, message_id=99)) == {(group, 99)}, \
            "a copy drawn before the block is brought up to date, alone"
        assert "уже в блоке" in answers[-1][0]
        assert await feed_one(tap(5, lift)) == set() and store.blocked(key) is not None, \
            "nor can a stranger lift one"
        assert "только админы" in answers[-1][0]

        assert await feed_one(tap(7, lift)) == every
        assert "разблокирован" in answers[-1][0] and store.blocked(key) is None
        assert all("в блоке" not in text and row[-1].text == "🚫 Блок" for *_, text, row in edits)
        assert await feed_one(tap(7, lift)) == {(group, 177)}
        assert "уже не в блоке" in answers[-1][0], "a double tap lifts nothing"

        late["answer"] = True
        try:
            assert await feed_one(tap(7, block)) == every, \
                "an answer Telegram refuses as too old does not cost the redraw"
        finally:
            late["answer"] = False
        assert store.blocked(key) is not None
        assert await feed_one(tap(7, lift)) == every

        await feed_one(tap(7, f"ban:{nobody}:1"))
        assert "неизвестен" in answers[-1][0] and answers[-1][1]
        for data in ("ban:424242424:1", "ban:²:1", f"ban:{first}"):
            await feed_one(tap(7, data))
            assert "не найден" in answers[-1][0] and answers[-1][1], data
        await fake.session.close()

    real, bot.bot = bot.bot, fake
    try:
        asyncio.run(taps())
    finally:
        bot.bot = real
        store.block(key, None)


def test_blocked_lists_every_block_and_unblock_lifts_one():
    """The one place a block can be found once its card is gone."""
    empty = Msg()
    asyncio.run(bot.cmd_blocked(empty))
    assert "Никто не заблокирован" in empty.replies[0]
    stranger = Msg(user_id=999)
    asyncio.run(bot.cmd_blocked(stranger))
    assert "только для админов" in stranger.replies[0]

    now = store.now()
    # Keys no order has: /unblock redraws the author's cards, and these have none.
    store.block("telegram:4243", {"name": "@CmdSpam", "by": 7, "by_name": "Admin", "at": now})
    store.block("reddit:cmdspam", {"name": "u/CmdSpam", "by": 7, "by_name": "A & B", "at": now})
    store.block("hn:twin", {"name": "twin", "by": 7, "at": now - 60})
    store.block("reddit:twin", {"name": "twin", "by": 7, "at": now - 60})
    try:
        listed = Msg()
        asyncio.run(bot.cmd_blocked(listed))
        text = "\n".join(listed.replies)
        for key in ("telegram:4243", "reddit:cmdspam", "hn:twin", "reddit:twin"):
            assert f"<code>{key}</code>" in text, key
        assert "A &amp; B" in text and "(4)" in text, "escaped, and counted"
        assert text.count("Заблокировал(а) 7") == 1, "who blocked is said once per group"

        def unblock(arg: str) -> str:
            m = Msg()
            asyncio.run(bot.cmd_unblock(m, args(arg)))
            return m.replies[0]

        assert "Использование" in unblock("") and "&lt;" in unblock("")
        assert "не в блоке" in unblock("nobody")
        assert "несколько" in unblock("twin"), "a name two platforms share needs the key"
        assert "Разблокирован" in unblock("hn:twin") and store.blocked("hn:twin") is None
        assert "Разблокирован" in unblock("twin"), "and once it is one, the name does"
        assert "Разблокирован" in unblock("CMDSPAM") and store.blocked("telegram:4243") is None, \
            "by the name, with or without @, whatever its case"
        assert "Разблокирован" in unblock("u/cmdspam") and store.blocked("reddit:cmdspam") is None
        assert store.list_blocked() == []
    finally:
        for key in ("telegram:4243", "reddit:cmdspam", "hn:twin", "reddit:twin"):
            store.block(key, None)


def test_block_command_finds_an_author_with_no_card():
    """/block: the bots that cost the most never get a card to press «Блок»
    on. Only an author the journal saw post, by key, id or handle — never by
    a display name — and a list is blocked whole or not at all."""
    keys = ("telegram:55501", "reddit:cmdtrainer", "mail:make/cmdforum", "mail:n8n/cmdforum",
            "telegram:55502", "telegram:55503", "hn:cmdspambot", "reddit:55598",
            "hn:CmdCase", "hn:cmdcase", "telegram:55505", "hn:cmdjohn", "reddit:cmdsmith",
            "mail:li/cmdacme cmdcorp", "mail:li/cmdacme", "hn:cmdcorp")
    chat = "telegram:-1005550001"
    rows: list[tuple[str, str]] = []

    def wrote(source: str, ext: str, author: str, author_id: str | None, ago: int = 0) -> None:
        ext = f"blockcmd-{ext}"
        rows.append((source, ext))
        pipeline._journal(Post(source=source, external_id=ext, text="спам", url="l",
                               author=author, author_id=author_id), "stage1")
        store.conn().execute("UPDATE journal SET at = at - ? WHERE source = ? AND external_id = ?",
                             (ago, source, ext))

    # A bot that renamed itself: one author, counted whole, under its new name.
    wrote(chat, "old", "@CmdOldName", "55501", ago=600)
    for i in range(3):
        wrote(chat, f"flood{i}", "@CmdFlooder", "55501")
    # A picture with no caption: journalled with the name and no id, which is
    # no key — not one more of the flooder's posts.
    rows.append((chat, "blockcmd-pic"))
    pipeline.skipped(Post(source=chat, external_id="blockcmd-pic", text="", url="l",
                          author="@CmdFlooder"), "no_text")
    wrote("reddit:blockcmd", "t1", "u/CmdTrainer", "cmdtrainer")
    wrote("mail:n8n", "m1", "CmdForum", "n8n/cmdforum")
    wrote("mail:make", "m2", "CmdForum", "make/cmdforum")
    # Display names: «Анна Смирнова» typed is two entries, and a stranger is
    # plain «Анна».
    wrote(chat, "anna1", "Анна Смирнова", "55502")
    wrote(chat, "anna2", "Анна", "55503")
    wrote("hn:blockcmd", "h1", "cmdspambot", "cmdspambot")
    wrote("reddit:blockcmd", "digits", "u/55598", "55598")
    wrote("hn:blockcmd", "case1", "CmdCase", "CmdCase")
    for i in range(3):
        wrote("hn:blockcmd", f"case{i + 2}", "cmdcase", "cmdcase")
    # Every word of a name with a space in it is somebody's handle elsewhere.
    wrote(chat, "john", "Cmdjohn Cmdsmith", "55505")
    wrote("hn:blockcmd", "john", "cmdjohn", "cmdjohn")
    wrote("reddit:blockcmd", "smith", "u/cmdsmith", "cmdsmith")
    wrote("mail:li", "acme1", "Cmdacme Cmdcorp", "li/cmdacme cmdcorp")
    wrote("mail:li", "acme2", "Cmdacme", "li/cmdacme")
    wrote("hn:blockcmd", "corp", "cmdcorp", "cmdcorp")
    store.conn().commit()
    card = store.insert_order(
        "block command card", dict(SHOP_ORDER, source="reddit:blockcmd",
                                   author={"key": "reddit:cmdtrainer", "name": "u/CmdTrainer"}),
        ["l"])
    redrawn = []

    async def refresh(order_id, payload, links, *_, **__):
        redrawn.append(order_id)

    def block(arg: str | None, user_id: int = 7) -> str:
        m = Msg(user_id=user_id)
        m.from_user.full_name = "Admin & Co"
        asyncio.run(bot.cmd_block(m, args(arg)))
        return "\n".join(m.replies)

    def blocked() -> set[str]:
        return {r["author"] for r in store.list_blocked()}

    saved, bot.refresh = bot.refresh, refresh
    try:
        assert "только для админов" in block("@CmdFlooder", user_id=999)
        assert blocked() == set(), "a stranger blocks nobody"
        assert "Использование" in block("") and "&lt;" in block(None)

        text = block("@cmdflooder")
        assert "@CmdFlooder" in text and "<code>telegram:55501</code>" in text, \
            "by its username, whatever its case: the key is the sender id"
        assert f"постов за {cfg.journal_days} дн.: 4" in text, \
            "every post under either name, and not the picture, which had no key"
        ban = store.blocked("telegram:55501")
        assert (ban["name"], ban["by"], ban["by_name"], ban["order_id"]) == \
            ("@CmdFlooder", 7, "Admin & Co", None), "as the button stores it, with no card"
        assert balanced(text) and "/unblock" in text

        text = block("Анна, Смирнова\nu/CMDTRAINER reddit:u/CmdTrainer")
        assert blocked() == {"telegram:55501"}, "one entry that names nobody, nobody is blocked"
        assert "<code>Анна</code>" in text and "<code>Смирнова</code>" in text \
            and "Никого не заблокировал" in text, "a display name is no handle"
        assert "u/CMDTRAINER → <code>reddit:cmdtrainer</code>" in text, "what it would have blocked"
        assert "reddit:u/CmdTrainer → <code>reddit:cmdtrainer</code>" in text
        assert "Никого не заблокировал" in block("@cmdspambot"), \
            "an @name is a Telegram username, not a namesake on Hacker News"
        assert "Никого не заблокировал" in block("55598"), "a bare number is a Telegram id"
        assert "Никого не заблокировал" in block("999999999"), \
            "and one nobody posted under is no one"
        text = block("cmdforum")
        assert "<code>mail:n8n/cmdforum</code>" in text \
            and "<code>mail:make/cmdforum</code>" in text \
            and "нескольких" in text, "a handle on two forums names both keys"
        assert "нескольких" in block("cmdcase") and blocked() == {"telegram:55501"}
        assert balanced(text)
        text = block("Cmdjohn Cmdsmith")
        assert "<code>Cmdjohn Cmdsmith</code>" in text and "запятыми" in text, \
            "bare words side by side are one name, not cmdjohn on HN and cmdsmith on Reddit"
        assert blocked() == {"telegram:55501"}

        text = block("u/CMDTRAINER, mail:make/cmdforum\nhn:CmdCase u/55598 @CmdFlooder,"
                     " cmdspambot, mail:li/cmdacme cmdcorp")
        assert blocked() == {"telegram:55501", "reddit:cmdtrainer", "mail:make/cmdforum",
                             "hn:CmdCase", "hn:cmdspambot", "reddit:55598",
                             "mail:li/cmdacme cmdcorp"}, \
            "a key picks one forum, a key typed whole the one whose case it has, and a" \
            " LinkedIn key keeps its space"
        assert store.blocked("reddit:cmdtrainer")["name"] == "u/CmdTrainer"
        assert redrawn == [card], "a card of theirs still on disk says so, as the button's would"
        assert "уже в блоке — заблокировал(а) Admin &amp; Co" in text
        assert balanced(text)
        text = block("@CmdFlooder telegram:55501")
        assert text.count("<code>telegram:55501</code>") == 1, "one author, one line"

        def unblock(arg: str) -> str:
            m = Msg()
            asyncio.run(bot.cmd_unblock(m, args(arg)))
            return m.replies[0]

        assert "Разблокирован" in unblock("CmdTrainer") \
            and store.blocked("reddit:cmdtrainer") is None, \
            "/unblock takes back by the id what /block blocked by it"
        assert "Разблокирован" in unblock("@CmdFlooder") and store.blocked("telegram:55501") is None

        saved_days, cfg.journal_days = cfg.journal_days, 0
        try:
            assert "Журнал выключен" in block("@CmdFlooder")
            assert store.blocked("telegram:55501") is None
        finally:
            cfg.journal_days = saved_days
    finally:
        bot.refresh = saved
        for key in keys:
            store.block(key, None)
        store.conn().executemany("DELETE FROM journal WHERE source = ? AND external_id = ?", rows)
        # Out of every later check's way.
        store.conn().execute("UPDATE orders SET norm = 'x' WHERE id = ?", (card,))
        store.conn().commit()


def test_draft_is_rendered_as_a_copy_block():
    text = bot.render_draft({"role": "Верстальщик", "reply": "Привет!\n1. <b>Макет</b>?"})
    assert "<pre>" in text and "Верстальщик" in text
    assert "&lt;b&gt;Макет&lt;/b&gt;" in text, "a draft is text, never markup"


# --- stage 3: the score -------------------------------------------------------

SOLIDITY = {
    "role": "Solidity-разработчик",
    "stack": ["Solidity", "Hardhat"],
    "description": "Стейкинг-контракт ERC-20 с таймлоком: написать, покрыть тестами, задеплоить.",
}
STAKING = "Нужен стейкинг-контракт ERC-20 на Solidity с таймлоком, тесты и деплой, бюджет 2000$."
BROKEN_SCORE = {
    "role": "Backend GraphQL",
    "stack": ["GraphQL", "Apollo"],
    "description": "Поднять GraphQL-шлюз перед тремя REST-сервисами, с кешированием.",
}
RUST_JOB = {
    "role": "Rust-разработчик",
    "stack": ["Rust", "Tokio"],
    "description": "Штатная позиция в офисе в Казани, оклад, полный день.",
}


@contextlib.contextmanager
def profile_dir(team: str, portfolio: str | None = None):
    """A throwaway PROFILE_DIR, so no check depends on what the team wrote."""
    import tempfile
    saved = cfg.profile_dir
    with tempfile.TemporaryDirectory() as d:
        (pathlib.Path(d) / "team.md").write_text(team, encoding="utf-8")
        if portfolio is not None:
            (pathlib.Path(d) / "portfolio.md").write_text(portfolio, encoding="utf-8")
        cfg.profile_dir = d
        try:
            yield
        finally:
            cfg.profile_dir = saved


def test_score_rides_along_with_the_order():
    """A new order gets stage 3's verdict next to its draft, stored with the
    card so a repost's refresh and /last redraw it — and the message itself is
    kept whole, for the card's text link."""
    assert config.Config.score_tiers == frozenset({"a", "b"}), "on out of the box, both tiers"
    scored, sent = [], []

    async def fake_parse(context, candidate, about=""):
        return dict(SOLIDITY, tier="a", reject=None, is_order=True, client="@defi")

    async def fake_score(payload, text, posted_at=0):
        scored.append((payload["role"], text, posted_at))
        # A repost folded in while the score is on its way: its refresh finds
        # no card to edit yet, so the card has to go out with its link on it.
        store.append_link(store.last_orders(1)[0]["id"], "https://t.me/c/5/2")
        return {"n": 4, "summary": "Наш стек, бюджет впритык", "cases": [], "stale": False}

    async def fake_draft(payload, text):
        assert "score" not in payload, "the two run side by side; neither waits on the other"
        return "Привет! Контракт — это к нам."

    async def fake_deliver(order_id, payload, links):
        sent.append((order_id, payload, links))

    saved = llm.parse, llm.score_order, llm.draft_reply, notify.deliver, cfg.score_tiers
    llm.parse, llm.score_order, llm.draft_reply = fake_parse, fake_score, fake_draft
    notify.deliver, cfg.score_tiers = fake_deliver, frozenset({"a", "b"})
    try:
        asyncio.run(pipeline._handle(Post(
            source=reader.source_key(-1015), external_id="1", text=STAKING,
            url="https://t.me/c/5/1", author="@defi", created_at=1_700_000_000,
        )))
    finally:
        llm.parse, llm.score_order, llm.draft_reply, notify.deliver, cfg.score_tiers = saved

    assert scored == [("Solidity-разработчик", STAKING, 1_700_000_000)], \
        "the model gets the parsed fields, the client's own words and when they were posted"
    order_id, payload, links = sent[0]
    assert payload["score"]["n"] == 4 and payload["reply"].startswith("Привет!")
    assert links == ["https://t.me/c/5/1", "https://t.me/c/5/2"], \
        "a repost that landed while the card waited is on the card"
    row = store.get_order(order_id)
    stored = json.loads(row["payload"])
    assert stored["score"] == payload["score"] and stored["reply"] == payload["reply"], \
        "a restart loses neither"
    assert row["text"] == STAKING, "the message is kept whole, not only stage 2's retelling"
    assert "4/5" in bot.render(stored, json.loads(row["links"]))


def test_a_score_that_breaks_never_costs_the_card():
    """score_order promises not to raise. If it ever does, the order is already
    stored and counted — a card not sent now is never sent."""
    sent = []

    async def fake_parse(context, candidate, about=""):
        return dict(BROKEN_SCORE, tier="a", reject=None, is_order=True, client="@gql")

    async def fake_score(payload, text, posted_at=0):
        raise AttributeError("'int' object has no attribute 'get'")

    async def fake_draft(payload, text):
        return None

    async def fake_deliver(order_id, payload, links):
        sent.append(payload)

    saved = llm.parse, llm.score_order, llm.draft_reply, notify.deliver, cfg.score_tiers
    llm.parse, llm.score_order, llm.draft_reply = fake_parse, fake_score, fake_draft
    notify.deliver, cfg.score_tiers = fake_deliver, frozenset({"a", "b"})
    try:
        asyncio.run(pipeline._handle(post(
            reader.source_key(-1017), "1", "Нужен GraphQL-шлюз перед тремя REST-сервисами.",
            "https://t.me/c/7/1", "@gql",
        )))
    finally:
        llm.parse, llm.score_order, llm.draft_reply, notify.deliver, cfg.score_tiers = saved
    assert len(sent) == 1 and "score" not in sent[0], "the card goes out, without a score"


def test_tiers_it_cannot_read_stop_the_start():
    """Scoring and drafts are on unless SCORE_TIERS and REPLY_TIERS say
    otherwise, so `true` or `1` must not quietly read as "off"."""
    for name in ("SCORE_TIERS", "REPLY_TIERS"):
        try:
            for value, ok in (("a b", True), ("A", True), ("", True), ("true", False), ("1", False)):
                os.environ[name] = value
                try:
                    config.validate()
                except SystemExit as exc:
                    assert not ok and name in str(exc), (name, value)
                else:
                    assert ok, f"{name}={value!r} must stop the start"
        finally:
            os.environ.pop(name, None)


def test_score_is_only_for_the_configured_tiers():
    scored = []

    async def fake_parse(context, candidate, about=""):
        return dict(RUST_JOB, tier="b", reject=None, is_order=True, client="@hr2")

    async def fake_score(payload, text, posted_at=0):
        scored.append(text)
        return {"n": 3, "summary": "", "cases": [], "stale": False}

    async def fake_deliver(order_id, payload, links):
        assert "score" not in payload

    saved = llm.parse, llm.score_order, notify.deliver, cfg.score_tiers
    llm.parse, llm.score_order, notify.deliver = fake_parse, fake_score, fake_deliver
    cfg.score_tiers = frozenset({"a"})
    try:
        asyncio.run(pipeline._handle(post(
            reader.source_key(-1016), "1", "Нужен Rust-разработчик, детали в личку.",
            "https://t.me/c/6/1", "@hr2",
        )))
    finally:
        llm.parse, llm.score_order, notify.deliver, cfg.score_tiers = saved
    assert scored == [], "tier b is outside SCORE_TIERS=a"


def test_score_reads_the_profile_and_distrusts_the_model():
    """What goes over the wire is the profile and the order; what comes back is
    checked wherever it can be, the way stage 2's quote is."""
    seen = {}
    body = {"fit": ["Solidity"], "gaps": [], "stale": False, "summary": "Ядро: <контракты>",
            "cases": ["Стейкинг на EVM", "Выдуманный кейс"], "score": 5}
    answer = {"json": body}

    class Fake:
        class chat:
            class completions:
                @staticmethod
                async def create(model, messages, **kw):
                    seen.update(model=model, system=messages[0]["content"],
                                user=messages[1]["content"])
                    return type("R", (), {"choices": [type("C", (), {
                        "message": type("M", (), {
                            "content": json.dumps(answer["json"], ensure_ascii=False)})})]})

    team = "<!-- заметка для себя -->\n# Кто мы\nСмарт-контракты на Solidity.\n# Не берём\n- 1С"
    portfolio = ("<!--\n## Пример из комментария\n-->\n"
                 "## Стейкинг на EVM\nСтек: Solidity\n\n## Бот записи\nСтек: aiogram\n")
    clean = dict(SOLIDITY, tier="a", reject=None)

    def score(order=clean, posted_at=0):
        return asyncio.run(llm.score_order(order, STAKING, posted_at))

    alerts = []

    async def fake_alert(text):
        alerts.append(text)

    orig, orig_alert = llm.client, notify.alert
    llm.client, notify.alert = (lambda *_: Fake), fake_alert
    try:
        with profile_dir(team, portfolio):
            assert profile.cases() == {"Стейкинг на EVM", "Бот записи"}, \
                "a heading inside a comment is not a case"
            assert score(posted_at=int(time.time()) - 3 * 86400) == {
                "n": 5, "fit": ["Solidity"], "gaps": [], "cases": ["Стейкинг на EVM"],
                "stale": False,
            }, "a case the portfolio does not have is dropped"
            assert seen["model"] == cfg.model_score
            system, user = seen["system"], seen["user"]
            assert "Смарт-контракты на Solidity" in system and "## Бот записи" in system, \
                "the profile reaches the model"
            assert "заметка для себя" not in system, "the comments in it do not"
            assert "order of priority" in system, "a ranked list of what we take breaks ties"
            assert "TODAY:" in user and "3 days ago" in user, "the model can tell a stale order"
            assert STAKING in user and "Hardhat" in user, "the client's words and the fields"
            assert "STAGE 2 FLAG" not in user, "a clean order carries no flag"

            score(dict(SOLIDITY, tier="b", reject="vacancy"))
            assert "own staff" in seen["user"], "what made stage 2 doubt it"
            assert "POSTED: unknown" in seen["user"]
            score(dict(SOLIDITY, tier="b", reject=None))
            assert "names the concrete thing" in seen["user"], "tier b without a reason: no quote"

            body["stale"] = True
            assert score()["n"] == llm.STALE_CAP, "a stale order is capped, whatever the number"
            body["stale"] = "true"
            assert score()["n"] == llm.STALE_CAP, "so is one that says so as a string"
            body.update(stale=False, score="4")
            assert score()["n"] == 4, "a number sent as a string still counts"
            body["score"] = 4.0
            assert score()["n"] == 4, "and so does a whole float"
            for bad in (7, 0, None, "четыре", True, 4.5):
                body["score"] = bad
                assert score() is None, f"{bad!r} is no score"

            body.update(score=4, cases=["## Стейкинг на EVM", "бот ЗАПИСИ", "Стейкинг на EVM"])
            assert score()["cases"] == ["Стейкинг на EVM", "Бот записи"], \
                "a case cited with its hashes or in other case is still that case, once"

            # Valid JSON that is not an object: a bare number, a list. Retried
            # like any non-answer, and in the end no score — never a raise,
            # which in the pipeline would have cost the whole card.
            for not_an_object in (4, [4, 5], "4"):
                answer["json"] = not_an_object
                assert score() is None, f"{not_an_object!r} is no answer"
            answer["json"] = body
            assert alerts, "three calls in a row with no answer is what the admins hear about"

        with profile_dir(team):
            body["score"] = 3
            assert score()["cases"] == [], "no portfolio.md, nothing to cite"
            assert "(empty" in seen["system"]
    finally:
        llm.client, notify.alert = orig, orig_alert
        llm._gates.clear()


def test_score_never_holds_up_the_card():
    async def hang(model, messages, **kw):
        await asyncio.sleep(5)

    class Stuck:
        class chat:
            class completions:
                create = staticmethod(hang)

    orig_client, orig_timeout = llm.client, cfg.score_timeout
    llm.client, cfg.score_timeout = lambda *_: Stuck, 0.05
    try:
        assert asyncio.run(llm.score_order(dict(SOLIDITY, tier="a"), STAKING)) is None
    finally:
        llm.client, cfg.score_timeout = orig_client, orig_timeout
        llm._gates.clear()


def test_scoring_will_not_start_without_a_profile():
    profile.validate()  # off: nothing to check
    saved = cfg.score_tiers
    cfg.score_tiers = frozenset({"a"})
    try:
        with profile_dir("<!-- одни заметки -->"):
            try:
                profile.validate()
            except SystemExit as exc:
                assert "team.md" in str(exc)
            else:
                raise AssertionError("scoring against an empty team.md must stop the start")
        with profile_dir("# Кто мы\nБоты."):
            profile.validate()  # no portfolio yet is a warning, not a stop
        profile.validate()  # the profile shipped in the repo is enough to switch it on
    finally:
        cfg.score_tiers = saved


def test_card_leads_with_the_score():
    score = {"n": 4, "fit": ["наш <стек>"], "gaps": ["нет кейса"], "cases": ["Бот записи"],
             "stale": True}
    card = bot.render(dict(ORDER, score=score), ["https://t.me/chat1/10"])
    first = card.split("\n")[0]
    assert "4/5" in first and "Backend-разработчик" in first and "⏳" in first, \
        "the verdict and what the order is: the line a notification shows"
    assert "✅ наш &lt;стек&gt;\n❌ нет кейса" in card, "the reasons, escaped, a line each"
    assert "📁 Похожий кейс: Бот записи" in card, "a case of ours, not the order's name"
    assert "/5" not in bot.render(ORDER, ["https://t.me/chat1/10"]), "no score, no number"
    old = dict(score, fit=[], gaps=[], summary="Unity — не наше")
    assert "<i>Unity — не наше</i>" in bot.render(dict(ORDER, score=old), []), \
        "a card scored before fit and gaps still says why"
    fresh = dict(score, stale=False)
    doubtful = bot.render(dict(ORDER, tier="b", reject="vacancy", score=fresh), [])
    assert doubtful.index("4/5") < doubtful.index("Спорное")
    assert "⏳" not in doubtful

    saved = cfg.score_tiers
    try:
        cfg.score_tiers = frozenset({"a"})
        assert bot.render(ORDER, []).startswith("⚪ <b>без оценки"), \
            "a scored tier with no score says so"
        cfg.score_tiers = frozenset()
        assert bot.render(ORDER, []).startswith("<b>Backend-разработчик</b>"), \
            "scoring off, nothing to explain"
    finally:
        cfg.score_tiers = saved

    low = bot.render(dict(ORDER, score=dict(score, n=2, stale=False)), ["https://t.me/chat1/10"])
    assert "❌ нет кейса" in low and "@someclient" in low, "a low score still says why, and who"
    assert "FastAPI" not in low and "REST API" not in low, "and nothing else"
    assert bot._quiet(dict(ORDER, score={"n": 2})) and not bot._quiet(dict(ORDER, score={"n": 3}))
    assert not bot._quiet(ORDER), "no score is not a low score"


def test_card_buttons():
    saved = bot.BOT_USERNAME
    try:
        bot.BOT_USERNAME = "orders_bot"
        buttons = bot._keyboard(42, dict(ORDER, reply="Привет!"), ["https://t.me/chat1/10"])
        post, text, draft = buttons.inline_keyboard[0]
        ref = bot.text_ref(42)
        assert post.url == "https://t.me/chat1/10"
        assert text.url == f"https://t.me/orders_bot?start={ref}"
        assert draft.callback_data == "reply:42"
        assert re.fullmatch(r"text_42_[0-9a-f]{12}", ref), "signed, within Telegram's alphabet"
        assert bot.text_ref(43) != f"text_43_{ref.rsplit('_', 1)[1]}", "per order"
        only = bot._keyboard(42, ORDER, ["l"]).inline_keyboard[0]
        assert [b.text for b in only] == ["📄 Текст"], "a link Telegram would refuse is left out"
        (pitch,) = buttons.inline_keyboard[1]
        assert (pitch.text, pitch.callback_data) == ("📨 Отписал", "pitch:42:1"), \
            "«Отписал» on a row of its own, under what a card is opened for"
        marked = bot._keyboard(42, ORDER, [], {"by": 5, "name": "Ops", "at": 1}).inline_keyboard
        assert (marked[-1][0].text, marked[-1][0].callback_data) == ("✅ Отписано", "pitch:42:0"), \
            "a marked card says so on the button, which offers to take it back"
        bot.BOT_USERNAME = ""
        assert [[b.text for b in row] for row in bot._keyboard(42, ORDER, []).inline_keyboard] \
            == [["📨 Отписал"]], "no text link before the bot knows its name"
        assert bot._keyboard(0, ORDER, []) is None, "and nothing to mark without an order"
    finally:
        bot.BOT_USERNAME = saved


def test_llm_alerts_after_repeated_failures():
    """A dead provider must reach the admins, once, and again only after the
    cooldown — not on every request for six hours."""
    sent = []
    orig_alert, orig_client = notify.alert, llm.client
    llm._gates.clear()

    async def fake_alert(text):
        sent.append(text)

    class Boom:
        class chat:
            class completions:
                @staticmethod
                async def create(**kw):
                    raise RuntimeError("401 subscription expired")

    notify.alert, llm.client = fake_alert, lambda *_: Boom
    try:
        async def run():
            for _ in range(6):
                try:
                    await llm._json_call("m", "s", "u")
                except RuntimeError:
                    pass
            assert len(sent) == 1, f"one alert per outage window, got {len(sent)}"
            assert "401 subscription expired" in sent[0]

            # Cooldown elapsed: the outage is still on, so remind them.
            llm._gate("m").alerted_at -= llm.cfg.llm_alert_every
            try:
                await llm._json_call("m", "s", "u")
            except RuntimeError:
                pass
            assert len(sent) == 2, "a lasting outage is re-reported after the cooldown"

        asyncio.run(run())
        assert llm._gate("m").fails == 7

        # And recovery closes the loop.
        class Fine:
            class chat:
                class completions:
                    @staticmethod
                    async def create(**kw):
                        return type("R", (), {"choices": [type("C", (), {
                            "message": type("M", (), {"content": '{"ids": []}'})})]})
        llm.client = lambda *_: Fine
        assert asyncio.run(llm._json_call("m", "s", "u")) == {"ids": []}
        assert llm._gate("m").fails == 0 and llm._gate("m").alerted_at is None
        assert len(sent) == 3 and "снова" in sent[2]
    finally:
        notify.alert, llm.client = orig_alert, orig_client
        llm._gates.clear()


def test_a_stray_model_costs_a_retry_not_the_batch():
    """`openrouter/free` is a different model every call, and some of them are
    not chat models at all — a content-safety classifier answers "User Safety:
    safe" to any prompt. That used to send the whole batch past stage 1."""
    replies = ["User Safety: safe", "```json\n{\"ids\": [1]}\n```"]
    calls = []
    orig_alert, orig_client = bot.alert, llm.client
    llm._gates.clear()

    async def fake_alert(text):
        pass

    def answering(queue):
        class Fake:
            class chat:
                class completions:
                    @staticmethod
                    async def create(**kw):
                        calls.append(kw["model"])
                        content = queue.pop(0)
                        return type("R", (), {"choices": [type("C", (), {
                            "message": type("M", (), {"content": content})})]})
        return Fake

    bot.alert = fake_alert
    try:
        llm.client = lambda *_: answering(replies)
        assert asyncio.run(llm.classify(["чат", "ищу разработчика"])) == [False, True]
        assert len(calls) == 2, "the unusable answer is retried, not swallowed"
        assert llm._gate(cfg.model_cheap).fails == 0, "a retry that worked is not an outage"

        # Fenced or prefixed, the object still gets dug out without a second call.
        llm.client = lambda *_: answering(['Here you go:\n{"ids": [0]}'])
        assert asyncio.run(llm.classify(["ищу бота"])) == [True]

        # And when nothing parses, the old promise holds: recall over precision.
        llm.client = lambda *_: answering(["nope"] * llm._JSON_ATTEMPTS)
        assert asyncio.run(llm.classify(["a", "b"])) == [True, True]
    finally:
        bot.alert, llm.client = orig_alert, orig_client
        llm._gates.clear()


# --- a provider that is down -------------------------------------------------

def api_error(status: int, body: object = None, headers: dict | None = None) -> openai.APIStatusError:
    """A provider's error, the way the openai SDK raises it."""
    request = httpx2.Request("POST", "https://llm.test/v1/chat/completions")
    response = httpx2.Response(status, request=request, headers=headers or {})
    kind = {400: openai.BadRequestError, 401: openai.AuthenticationError,
            403: openai.PermissionDeniedError, 429: openai.RateLimitError}.get(status)
    kind = kind or (openai.InternalServerError if status >= 500 else openai.APIStatusError)
    return kind(f"Error code: {status} - {body}", response=response, body=body)


def answered(content: object):
    return type("R", (), {"choices": [type("C", (), {
        "message": type("M", (), {"content": content})})]})


def daily_limit(reset_in: float) -> openai.RateLimitError:
    """Last night's error, word for word where it matters: OpenRouter puts the
    reset into the body, as an epoch in milliseconds."""
    return api_error(429, {"error": {
        "message": "Rate limit exceeded: free-models-per-day-high-balance. ",
        "code": 429,
        "metadata": {"headers": {
            "X-RateLimit-Limit": "1000", "X-RateLimit-Remaining": "0",
            "X-RateLimit-Reset": str(int((time.time() + reset_in) * 1000)),
        }},
    }})


def moderated() -> openai.PermissionDeniedError:
    return api_error(403, {"error": {"code": 403, "message": "Input flagged", "metadata": {
        "reasons": ["violence"], "flagged_input": "...", "provider_name": "x"}}})


def paused() -> list[str]:
    return [model for model, _, down in llm.state() if down]


@contextlib.contextmanager
def provider(create, retry_min: float = 0.01, retry_max: float = 0.05):
    """llm.client answering through `create`, the outage state of a fresh
    process, retries in hundredths of a second, and the alerts in a list."""
    class Fake:
        class chat:
            class completions:
                pass

    Fake.chat.completions.create = staticmethod(create)
    alerts: list[str] = []

    async def fake_alert(text):
        alerts.append(text)

    saved = llm.client, cfg.llm_retry_min, cfg.llm_retry_max, notify.alert
    # The event waiting calls wake on belongs to the loop it was made in, and
    # every check runs in a new one: fresh gates on the way in, and none left
    # on the way out.
    llm.client = lambda *_: Fake
    fresh_gates()
    cfg.llm_retry_min, cfg.llm_retry_max, notify.alert = retry_min, retry_max, fake_alert
    try:
        yield alerts
    finally:
        llm.client, cfg.llm_retry_min, cfg.llm_retry_max, notify.alert = saved
        fresh_gates()


def fresh_gates() -> None:
    """Every model's standing forgotten, and the reserve's with it."""
    llm._gates.clear()
    llm._on_reserve.clear()
    llm._reserve.update(told=False, answers=0)
    llm._alarms.clear()
    llm._changes = None


@contextlib.contextmanager
def quick_pipeline():
    """pipeline.run() at test speed, and none of its state left behind."""
    saved = cfg.classify_wait
    cfg.classify_wait = 0.01
    try:
        yield
    finally:
        cfg.classify_wait = saved
        pipeline._arrived = pipeline._wake = None
        pipeline._running.clear()
        pipeline._marks.clear()


def stage_1_answers_all(kw) -> object:
    """Stage 1 saying yes to every message in the batch it was sent."""
    return answered(json.dumps({"ids": list(range(kw["messages"][1]["content"].count("### ")))}))


async def _settle(check, seconds: float = 10.0) -> None:
    for _ in range(int(seconds / 0.01)):
        if check():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("never settled")


async def _restart(worker: asyncio.Task | None = None) -> asyncio.Task:
    """What a stop does to the pipeline: every task of it gone, mid-await.
    Then a fresh start."""
    here = asyncio.current_task()
    tasks = [t for t in asyncio.all_tasks() if t is not here]
    for task in tasks:
        task.cancel()
    for task in tasks:
        with contextlib.suppress(asyncio.CancelledError):
            await task
    return asyncio.create_task(pipeline.run())


def queued(source: str) -> list[sqlite3.Row]:
    return store.conn().execute(
        "SELECT * FROM pending WHERE source = ? ORDER BY id", (source,)
    ).fetchall()


def test_what_counts_as_the_provider_being_down():
    """Down is about the provider or the account; anything else is about the
    one request. OpenRouter sends 403 for a key over its spending limit too,
    and only moderation is per request."""
    for status in (401, 402, 429):
        assert llm._certain(api_error(status)) and llm._outage(api_error(status)), status
    key_limit = api_error(403, {"error": {"code": 403, "message": "Key limit exceeded"}})
    assert llm._certain(key_limit), "a key over its limit is the account, not the post"
    assert not llm._outage(moderated()), "moderation is about this one input"
    for status in (404, 408, 500, 502, 503):
        error = api_error(status)
        assert llm._outage(error) and not llm._certain(error), \
            f"{status}: usually the provider, sometimes the request"
    for status in (400, 413, 422):
        assert not llm._outage(api_error(status)), status
    request = httpx2.Request("POST", "https://llm.test")
    assert llm._outage(openai.APIConnectionError(request=request))
    assert llm._outage(openai.APITimeoutError(request=request))
    assert not llm._outage(RuntimeError("401 subscription expired")), \
        "only what the provider said, never a guess from the words"


def test_the_reset_is_read_wherever_the_provider_puts_it():
    now = time.time()
    assert 3590 < llm._reset_after(daily_limit(3600)) <= 3600, "OpenRouter: the body, in ms"
    assert llm._reset_after(api_error(429, None, {"Retry-After": "7"})) == 7.0
    date = email.utils.formatdate(now + 120, usegmt=True)
    assert 110 < llm._reset_after(api_error(429, None, {"Retry-After": date})) <= 120, \
        "Retry-After as a date"
    assert 50 < llm._reset_after(api_error(429, None, {"X-RateLimit-Reset": str(int(now + 60))})) <= 60, \
        "an epoch in seconds"
    assert llm._reset_after(api_error(429, None, {"x-ratelimit-reset": "30"})) == 30.0, \
        "or the delay itself"
    for nothing in (api_error(429), api_error(429, "<html>busy</html>"),
                    api_error(503, {"error": {"metadata": "x"}}), RuntimeError("no response")):
        assert llm._reset_after(nothing) is None, nothing


def test_last_nights_rate_limit_is_waited_out_not_answered_no():
    """A night of 429s used to go into "мимо", post by post, while the alert
    said the pipeline had stopped. The call now waits for the reset the
    provider named and then answers — however many tries that takes."""
    calls = []
    failures = llm._JSON_ATTEMPTS + llm._STALL_AFTER  # more than any other failure gets

    async def create(**kw):
        calls.append(time.monotonic())
        if len(calls) <= failures:
            raise daily_limit(0.1)
        return answered('{"ids": [0]}')

    saved = cfg.llm_alert_after
    cfg.llm_alert_after = 2
    try:
        with provider(create, retry_min=0.01, retry_max=5.0) as alerts:
            assert asyncio.run(llm.classify(["ищу разработчика", "мем"])) == [True, False], \
                "the batch is classified, not waved through to stage 2"
            assert len(calls) == failures + 1
            assert all(b - a >= 0.08 for a, b in zip(calls, calls[1:])), \
                "each try waits for the reset, not for the backoff"
            assert llm.state() == [], "nothing paused, nothing failing"
            warned = alerts[0]
            assert "не теряются" in warned and "в очереди" in warned, \
                "the admins hear that the posts are kept, not that parsing stopped"
            assert "сбросится в" in warned, "and when the provider says it is back"
            assert cfg.model_cheap in warned, "and which model it is"
            assert "free-models-per-day" in warned, "with the provider's own words"
            assert "снова отвечает" in alerts[-1]
    finally:
        cfg.llm_alert_after = saved


def test_a_long_reset_is_still_asked_about_every_few_minutes():
    """A daily limit resets at midnight UTC, but credits bought at nine in the
    morning lift it at nine: the provider is asked again after LLM_RETRY_MAX."""
    with provider(None, retry_min=15, retry_max=600):
        gate = llm._gate("m")
        assert llm._hold(gate, daily_limit(10 * 3600), probe=False) == 600
        assert gate.resume_at is not None and gate.resume_at - time.time() > 9 * 3600, \
            "the reset itself is kept for the alert"
        assert 39 < llm._hold(gate, daily_limit(40), probe=True) <= 40, "a nearer one is waited out"
        assert llm._hold(gate, daily_limit(0.5), probe=True) == 15, "never sooner than LLM_RETRY_MIN"
        assert llm._hold(gate, daily_limit(-5), probe=True) == 15, "nor a reset already gone"
        gate.up()
        assert llm._hold(gate, api_error(503), probe=False) == 15
        assert llm._hold(gate, api_error(503), probe=True) == 30, "no reset named: the backoff doubles"
        assert llm._hold(gate, api_error(503), probe=False) <= 30, \
            "a call already in flight joins the wait instead of doubling it again"
        for _ in range(10):
            wait = llm._hold(gate, api_error(503), probe=True)
        assert wait == 600, "up to LLM_RETRY_MAX"
        assert paused() == ["m"] and llm._gate("other").down_until is None, \
            "limits are per model, and so is the pause"


def test_a_provider_that_is_down_is_asked_by_one_call_at_a_time():
    """Five calls fail together; after that one of them at a time goes to see
    whether the provider is back, and all five get their answer once it is."""
    state = {"down": True, "calls": 0, "probing": 0, "most": 0}

    async def create(**kw):
        state["calls"] += 1
        probing = state["calls"] > 5 and state["down"]
        if probing:
            state["probing"] += 1
            state["most"] = max(state["most"], state["probing"])
        try:
            if state["calls"] <= 5:
                await first_wave.wait()
            else:
                await asyncio.sleep(0.005)
            if state["down"]:
                raise daily_limit(-1)  # a limit with no useful reset: the backoff decides
            return answered('{"ok": %d}' % state["calls"])
        finally:
            if probing:
                state["probing"] -= 1

    async def go():
        calls = [asyncio.create_task(llm._json_call("m", "s", str(i))) for i in range(5)]
        while state["calls"] < 5:
            await asyncio.sleep(0)
        first_wave.set()
        for _ in range(20):
            await asyncio.sleep(0)
        # The first probe is 0.2s away, so nothing but the first wave has run.
        assert llm._gate("m").backoff == cfg.llm_retry_min, \
            "five calls failing at once are one failure, not five doublings"
        await asyncio.sleep(0.5)
        assert state["calls"] > 5 and state["most"] == 1, \
            "never more than one call at a time while it is down"
        state["down"] = False
        return await asyncio.wait_for(asyncio.gather(*calls), 5)

    with provider(create, retry_min=0.2, retry_max=0.2):
        first_wave = asyncio.Event()
        results = asyncio.run(go())
    assert len(results) == 5 and all("ok" in r for r in results)


def test_one_models_trouble_is_its_own():
    """A free model on its daily limit for the drafts used to trip the one
    counter every model shared: a 🚨 and a ✅ per order, all day."""
    async def create(**kw):
        if kw["model"] == "reply-model":
            raise api_error(400, {"error": {"message": "nope"}})
        return answered('{"ids": []}')

    saved = cfg.llm_alert_after
    cfg.llm_alert_after = 1
    try:
        with provider(create) as alerts:
            async def day():
                for _ in range(4):
                    with contextlib.suppress(openai.BadRequestError):
                        await llm._json_call("reply-model", "s", "u")
                    await llm._json_call(cfg.model_cheap, "s", "u")
            asyncio.run(day())
            assert len(alerts) == 1, alerts
            assert "reply-model" in alerts[0] and "без оценки и черновика" in alerts[0], \
                "and says what it costs: the cards go out without the draft, nothing waits"
            assert llm.state() == [("reply-model", 4, False)]
    finally:
        cfg.llm_alert_after = saved


def test_a_card_and_stage_1_still_give_up_on_a_refusal():
    """400 is about this request. The call retries it like an answer with no
    JSON and then raises; stage 1 waves the batch through to stage 2."""
    calls = []

    async def create(**kw):
        calls.append(kw)
        raise api_error(400, {"error": {"message": "Provider returned error"}})

    with provider(create):
        try:
            asyncio.run(llm._json_call("m", "s", "u"))
        except openai.BadRequestError:
            pass
        else:
            raise AssertionError("a refusal still ends in a raise")
        assert len(calls) == llm._JSON_ATTEMPTS
        assert paused() == [], "one request refused is not the provider down"
        assert llm._gate("m").fails == 1, "one call, one failure"
        assert asyncio.run(llm.classify(["a", "b"])) == [True, True]


def test_an_empty_answer_is_no_answer():
    """A reasoning model out of tokens, a content filter, a 200 with no choices:
    each used to read as "{}" — no ids, so a whole batch of "no" from stage 1,
    and "not an order" from stage 2."""
    for nothing in (answered(""), answered("  \n"), answered(None),
                    type("R", (), {"choices": None})(), type("R", (), {"choices": []})()):
        try:
            llm._content(nothing)
        except json.JSONDecodeError:
            pass
        else:
            raise AssertionError(f"{nothing!r} is not an answer")
    replies = iter([answered(""), type("R", (), {"choices": None})(), answered('{"ids": [1]}')])

    async def create(**kw):
        return next(replies)

    with provider(create):
        assert asyncio.run(llm.classify(["мем", "ищу разработчика"])) == [False, True], \
            "retried until something is said"

    async def shapeless(**kw):
        return answered('{"answer": "yes"}')

    with provider(shapeless):
        assert asyncio.run(llm.classify(["a", "b"])) == [True, True], \
            "an object without ids is not stage 1 saying no to everything"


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


# --- a chain of models ---------------------------------------------------------

FREE, SECOND, PAID = "nim:free-model", "openrouter:free-model-2:free", "openrouter:paid-model"
CHAIN = f"{FREE} {PAID}"


@contextlib.contextmanager
def chain_of(create, retry_min: float = 0.01, retry_max: float = 0.05):
    """provider(), with the provider told apart: `create(link, **kw)` gets the
    model it answers as, spelled the way MODEL_* spells it."""
    def client(name=config.DEFAULT_PROVIDER):
        class Fake:
            class chat:
                class completions:
                    @staticmethod
                    async def create(**kw):
                        return await answer(str(config.Link(name, kw["model"])), **kw)
        return Fake

    answer = create
    with provider(None, retry_min, retry_max) as alerts:
        llm.client = client
        yield alerts


def test_a_rate_limited_free_model_hands_the_call_on_and_takes_it_back():
    """NIM's 429 costs the call nothing: the same call is answered by the paid
    model at once, the free one is not asked while it is paused, and once it is
    due one call goes to see — after which it carries the traffic again."""
    calls = []
    state = {"limited": True}

    async def create(link, **kw):
        calls.append(link)
        if link == FREE and state["limited"]:
            raise api_error(429, {"error": {"message": "Too Many Requests"}})
        return answered('{"ids": [0]}')

    before = llm.answered(CHAIN)
    with chain_of(create, retry_min=1.0, retry_max=2.0) as alerts:
        async def go():
            assert await llm._json_call(CHAIN, "s", "u") == {"ids": [0]}
            assert calls == [FREE, PAID], "the same call, answered by the next model at once"
            assert paused() == [FREE]
            await llm._json_call(CHAIN, "s", "u")
            assert calls[2:] == [PAID], "a paused model is not asked at all"
            await asyncio.sleep(1.05)
            state["limited"] = False
            await llm._json_call(CHAIN, "s", "u")
            assert calls[3:] == [FREE], "once it is due, one call goes to see, and it is back"
            await llm._json_call(CHAIN, "s", "u")
            assert calls[4:] == [FREE]

        asyncio.run(go())
        assert paused() == [] and not alerts, "a free model resting is not news"
    assert llm.answered(CHAIN) - before == 4, "every answer counts for the chain, whoever gave it"


def test_a_free_model_that_is_down_is_gone_around_at_the_first_failure():
    """A lone model gets three tries before its post is set aside; with a model
    behind it there is no reason to try it twice."""
    request = httpx2.Request("POST", "https://llm.test")
    for failure in (api_error(503), api_error(404), openai.APITimeoutError(request=request),
                    openai.APIConnectionError(request=request)):
        calls = []

        async def create(link, **kw):
            calls.append(link)
            if link == FREE:
                raise failure
            return answered('{"ids": []}')

        with chain_of(create):
            assert asyncio.run(llm._json_call(CHAIN, "s", "u")) == {"ids": []}, failure
            assert calls == [FREE, PAID], (failure, calls)
            assert paused() == [FREE], failure


def test_a_refusal_moves_the_request_on_and_pauses_nobody():
    """A 400 is about the request — a context too long for the free model, say.
    The paid one gets that request; the free one keeps everybody else's."""
    calls = []

    async def create(link, **kw):
        calls.append(link)
        if link == FREE and "TOO LONG" in kw["messages"][1]["content"]:
            raise api_error(400, {"error": {"message": "context length exceeded"}})
        return answered('{"ids": []}')

    with chain_of(create):
        async def go():
            await llm._json_call(CHAIN, "s", "TOO LONG")
            assert calls == [FREE, PAID]
            assert paused() == [], "one request refused is not the model down"
            await llm._json_call(CHAIN, "s", "short")
            assert calls[2:] == [FREE], "the next request is the free model's again"
            assert llm._on_reserve == {}, "the reserve took one request, not the traffic"

        asyncio.run(go())

    # Refused by every model: raised, as a lone model's refusal always was.
    async def refuse(link, **kw):
        raise api_error(400, {"error": {"message": "nope"}})

    with chain_of(refuse):
        try:
            asyncio.run(llm._json_call(CHAIN, "s", "u"))
        except openai.BadRequestError:
            pass
        else:
            raise AssertionError("a request nobody will take ends in a raise")


def test_no_json_from_a_free_model_sends_the_retry_to_the_next():
    """At temperature 0 a model that could not answer in JSON once will not the
    second time either. A router alias would; a free model does not."""
    calls = []

    async def create(link, **kw):
        calls.append(link)
        return answered("I think the answer is yes" if link == FREE else '{"ids": [1]}')

    with chain_of(create):
        data = asyncio.run(llm._json_call(CHAIN, "s", "u", check=lambda d: llm._ids(d) is not None))
        assert data == {"ids": [1]} and calls == [FREE, PAID]
        assert paused() == [], "a model that answered is not down"

    # With the reserve down, it is asked again rather than the call waiting.
    calls.clear()
    replies = iter(["nope", '{"ids": [2]}'])

    async def reserve_down(link, **kw):
        calls.append(link)
        if link == PAID:
            raise api_error(429, {"error": {"message": "Rate limit exceeded"}})
        return answered(next(replies))

    with chain_of(reserve_down, retry_min=5, retry_max=5):
        assert asyncio.run(llm._json_call(CHAIN, "s", "u")) == {"ids": [2]}
        assert calls == [FREE, PAID, FREE], calls


def test_nobody_waits_for_a_free_model_being_probed():
    """A lone model's probe makes every other call wait for it: there is
    nowhere else to go. In a chain there is."""
    state = {"down": True}

    async def create(link, **kw):
        if link == PAID:
            return answered('{"ok": "paid"}')
        if state["down"]:
            raise api_error(429, {"error": {"message": "Rate limit exceeded"}})
        await release.wait()  # the probe hangs
        return answered('{"ok": "free"}')

    async def go():
        assert await llm._json_call(CHAIN, "s", "u") == {"ok": "paid"}
        state["down"] = False
        await asyncio.sleep(0.03)  # due for its probe
        probing = asyncio.create_task(llm._json_call(CHAIN, "s", "probe"))
        await asyncio.sleep(0.01)
        others = await asyncio.wait_for(
            asyncio.gather(*(llm._json_call(CHAIN, "s", str(i)) for i in range(3))), 1
        )
        assert others == [{"ok": "paid"}] * 3, "they go to the paid model, not behind the probe"
        release.set()
        assert await probing == {"ok": "free"}

    with chain_of(create):
        release = asyncio.Event()
        asyncio.run(go())


def test_with_every_model_down_the_chain_waits_as_one_model_did():
    """Nothing to fall back to: the call waits, the posts with it, and the
    admins hear that none of the models answers — and when one does."""
    state = {"down": True}
    calls = Counter()

    async def create(link, **kw):
        calls[link] += 1
        if state["down"]:
            raise api_error(429, {"error": {"message": "Rate limit exceeded"}})
        return answered('{"ids": []}')

    saved = cfg.llm_alert_after
    cfg.llm_alert_after = 2
    try:
        with chain_of(create, retry_min=0.01, retry_max=0.02) as alerts:
            async def go():
                call = asyncio.create_task(llm._json_call(CHAIN, "s", "u"))
                await _settle(lambda: calls[PAID] >= 4)
                assert not call.done(), "nothing answered: the call waits, it does not fail"
                state["down"] = False
                assert await asyncio.wait_for(call, 2) == {"ids": []}

            asyncio.run(go())
    finally:
        cfg.llm_alert_after = saved
    warned = [text for text in alerts if "не отвечает" in text]
    assert warned and "ни одна модель" in warned[0] and FREE in warned[0] and PAID in warned[0], alerts
    assert "снова отвечает" in alerts[-1], "whichever model answers first closes it"


def test_a_chain_stalls_only_when_all_of_it_fails():
    """Stalled is about the stage, so a free model's 5xx never counts toward it:
    only the failures with nothing left to go to do."""
    for slow in (FREE, PAID):
        calls = Counter()

        async def create(link, **kw):
            calls[link] += 1
            if link == slow:
                # One of them slower than the other's pause, as on a busy host:
                # which failures go around must not decide what the check sees.
                await asyncio.sleep(0.01)
            raise api_error(503, {"error": {"message": "upstream error"}})

        with chain_of(create, retry_min=0.001, retry_max=0.002):
            try:
                asyncio.run(llm._json_call(CHAIN, "s", "u"))
            except llm.Stalled:
                pass
            else:
                raise AssertionError("a chain that is out entirely hands its post back")
        # The first failure always has the untried reserve to go to, and does
        # not count: a chain that counted it would stall after _STALL_AFTER calls.
        assert sum(calls.values()) > llm._STALL_AFTER, (slow, calls)
        assert calls[FREE] >= 1 and calls[PAID] >= 1, (slow, calls)


def test_a_hung_free_model_leaves_the_reserve_its_half_of_the_budget():
    """The score waits SCORE_TIMEOUT for the whole chain. A free model that
    hangs used to get all of it, and the card went out without a score exactly
    when a paid model was there to give one."""
    seen = {}

    async def create(link, **kw):
        if link == FREE:
            seen["timeout"] = kw.get("timeout")
            await asyncio.sleep(kw.get("timeout") or 60)
            raise openai.APITimeoutError(request=httpx2.Request("POST", "https://llm.test"))
        return answered(json.dumps({"fit": [], "gaps": [], "cases": [], "stale": False,
                                    "summary": "ок", "score": 4}))

    saved = cfg.model_score, cfg.score_timeout
    cfg.model_score, cfg.score_timeout = CHAIN, 2.4
    try:
        with chain_of(create):
            score = asyncio.run(llm.score_order(dict(SOLIDITY, tier="a"), STAKING))
            assert score and score["n"] == 4, "the paid model answered within the budget"
            assert seen["timeout"] <= 1.2 + 0.01, seen
            assert paused() == [], "too slow for one call's budget is not down"
    finally:
        cfg.model_score, cfg.score_timeout = saved


def test_a_retired_model_is_reported_at_once_and_rested_long():
    """NIM retires models and answers 410 for them, before it looks at the key.
    It is not coming back: said at once, asked again only every LLM_RETRY_MAX."""
    retired = api_error(410, {
        "type": "about:blank", "title": "Gone", "status": 410,
        "detail": "The model 'meta/llama-3.3-70b-instruct' has reached its end of life"
                  " on 2026-08-26T09:00:00Z and is no longer available.",
    })
    assert llm._certain(retired) and llm._outage(retired), "never this request's doing"
    calls = []

    async def create(link, **kw):
        calls.append(link)
        if link == FREE:
            raise retired
        return answered('{"ids": []}')

    with chain_of(create, retry_min=0.01, retry_max=5) as alerts:
        async def go():
            for _ in range(3):
                await llm._json_call(CHAIN, "s", "u")
                await asyncio.sleep(0.02)

        asyncio.run(go())
        assert calls == [FREE, PAID, PAID, PAID], "rested for LLM_RETRY_MAX, not LLM_RETRY_MIN"
        assert len(alerts) == 1, alerts
        assert "снята" in alerts[0] and FREE in alerts[0] and "MODEL_" in alerts[0]
        assert llm.chain_state(CHAIN)[0]["gone"] == 410


def test_a_second_free_model_takes_over_before_the_paid_one():
    calls = []
    limited = {FREE}
    three = f"{FREE} {SECOND} {PAID}"

    async def create(link, **kw):
        calls.append(link)
        if link in limited:
            raise api_error(429, {"error": {"message": "Rate limit exceeded"}})
        return answered('{"ids": []}')

    with chain_of(create, retry_min=5, retry_max=5):
        async def go():
            await llm._json_call(three, "s", "u")
            assert calls == [FREE, SECOND], "the second free model, and the reserve untouched"
            limited.add(SECOND)
            await llm._json_call(three, "s", "u")
            assert calls[2:] == [SECOND, PAID], "the paid one only once both free ones are out"
            await llm._json_call(three, "s", "u")
            assert calls[4:] == [PAID]

        asyncio.run(go())


def test_the_admins_hear_when_only_the_paid_model_is_left():
    """Money, not posts: once, after LLM_FALLBACK_ALERT_AFTER, and once when a
    free model answers again."""
    state = {"limited": True}

    async def create(link, **kw):
        if link == FREE and state["limited"]:
            raise api_error(429, {"error": {"message": "Rate limit exceeded"}})
        return answered('{"ids": []}')

    saved = cfg.llm_fallback_alert_after
    cfg.llm_fallback_alert_after = 0.05
    try:
        with chain_of(create, retry_min=0.01, retry_max=0.02) as alerts:
            async def go():
                await llm._json_call(CHAIN, "s", "u")
                assert not alerts, "a stretch on the reserve is news only once it lasts"
                await asyncio.sleep(0.06)
                for _ in range(3):
                    await llm._json_call(CHAIN, "s", "u")
                assert len(alerts) == 1 and "платно" in alerts[0] and PAID in alerts[0], alerts
                assert "429" in alerts[0], "and why the free one is out"
                state["limited"] = False
                await asyncio.sleep(0.05)
                await llm._json_call(CHAIN, "s", "u")
                assert len(alerts) == 2 and "снова отвечают" in alerts[1], alerts

            asyncio.run(go())
    finally:
        cfg.llm_fallback_alert_after = saved


def test_a_model_that_refuses_json_mode_is_asked_without_it():
    """Some NIM models answer response_format with a 400 instead of ignoring
    it. The model is asked again without, and from then on never with."""
    seen = []

    async def create(link, **kw):
        seen.append("response_format" in kw)
        if "response_format" in kw:
            raise api_error(400, {"error": {
                "message": "response_format json_object is not supported for this model"}})
        return answered('Sure: {"ids": [0]}')

    with chain_of(create):
        async def go():
            assert await llm._json_call(FREE, "s", "u") == {"ids": [0]}
            assert seen == [True, False]
            await llm._json_call(FREE, "s", "u")
            assert seen[2:] == [False], "remembered"

        asyncio.run(go())
        assert paused() == [] and not llm.chain_state(FREE)[0]["json_mode"]


def test_thinking_out_loud_is_not_the_answer():
    thought = '<think>maybe {"ids": [5]}? no</think>\n{"ids": [1]}'
    assert llm._loads(llm._content(answered(thought))) == {"ids": [1]}
    for unfinished in ('<think>still going {"ids": [5]}', "<think>x</think>  "):
        try:
            llm._content(answered(unfinished))
        except json.JSONDecodeError:
            pass
        else:
            raise AssertionError(f"{unfinished!r} said nothing")


def test_model_chains_are_read_the_way_the_env_writes_them():
    links, Link = config.links, config.Link
    assert links("gpt-4o-mini") == (Link("llm", "gpt-4o-mini"),), "a bare name, as it always was"
    assert links("nim:a/b openrouter:q/w:free, openrouter:p") == (
        Link("nim", "a/b"), Link("openrouter", "q/w:free"), Link("openrouter", "p"))
    assert links("meta-llama/x:free") == (Link("llm", "meta-llama/x:free"),), \
        "a colon of the model's own is not a provider"
    assert [str(one) for one in links("llm:gpt-4o NIM:a")] == ["gpt-4o", "nim:a"]
    saved = cfg.model_cheap, dict(cfg.providers)
    try:
        for spec, said in (("nim:a", "NIM_API_KEY"), ("nim:", "no model"),
                           ("gpt-4o gpt-4o", "twice"), ("  ", "empty")):
            cfg.model_cheap = spec
            try:
                config.validate()
            except SystemExit as exc:
                assert said in str(exc) and "MODEL_CHEAP" in str(exc), (spec, exc)
            else:
                raise AssertionError(f"MODEL_CHEAP={spec!r} must stop the start")
        cfg.providers["nim"] = cfg.providers["nim"]._replace(api_key="k")
        cfg.model_cheap = "nim:a gpt-4o-mini"
        config.validate()
    finally:
        cfg.model_cheap = saved[0]
        cfg.providers.clear()
        cfg.providers.update(saved[1])


def test_the_stats_say_which_model_answered_and_what_the_reserve_took():
    free, paid = "nim:stats-free", "openrouter:stats-paid"
    state = {"limited": False}

    async def create(link, **kw):
        if link == free and state["limited"]:
            raise api_error(429, {"error": {"message": "Rate limit exceeded"}})
        resp = answered('{"ids": []}')
        resp.usage = type("U", (), {"total_tokens": 1500})()
        return resp

    today = store.day()
    before = store.llm_stats(today, today)
    with chain_of(create, retry_min=5, retry_max=5):
        async def go():
            for limited in (False, False, True, True):
                state["limited"] = limited
                await llm._json_call(f"{free} {paid}", "s", "u")

        asyncio.run(go())
    after = store.llm_stats(today, today)
    delta = {kind: n - before.get(kind, 0) for kind, n in after.items()}
    assert delta[f"llm:{free}"] == 2 and delta[f"llm:{paid}"] == 2, delta
    assert delta[f"llm-tok:{free}"] == 3000 and delta["llm-reserve"] == 2, delta
    assert store.GLOBAL not in store.stats_between(today, today), "not a feed's traffic"

    rows, total = bot.llm_usage({"llm:nim:a": 90, "llm:openrouter:b": 10,
                                 "llm-tok:nim:a": 1_200_000, "llm-reserve": 10})
    assert rows == [("a · nim", 90, "1.2M"), ("b · openrouter", 10, "—")], rows
    assert total == "всего 100 · резерв 10 (10 %)", total
    assert bot.llm_usage({"llm:nim:a": 645, "llm-reserve": 1})[1] == "всего 645 · резерв 1 (<1 %)", \
        "one paid answer in hundreds is not 0 %"
    assert bot.llm_usage({}) == ([], "")
    report = plain_all(bot.render_stats("Итоги", {"telegram:-1": {"seen": 1}}, {}, [], {},
                                        models={"llm:nim:a": 3}))
    assert "Модели: всего 3" in report and "a · nim · 3" in report, report


def test_status_and_llm_show_every_model_of_a_chain():
    saved = cfg.model_cheap, cfg.model_smart, dict(cfg.providers)
    cfg.model_cheap = cfg.model_smart = CHAIN
    cfg.providers["nim"] = cfg.providers["nim"]._replace(api_key="secret-nim-key")
    cfg.providers["openrouter"] = cfg.providers["openrouter"]._replace(api_key="")
    try:
        with chain_of(None, retry_min=60, retry_max=60):
            gate = llm._gate(FREE)
            gate.down_until, gate.error, gate.fails = time.monotonic() + 60, "429", 2
            status = "\n".join(bot.status_lines())
            assert "🔴 stage 1, stage 2: отвечают 1 из 2 — только резерв, платно" in status, status
            assert f"⏸ {bot._short(FREE)} — пауза до" in status, "what is down, once"
            assert "NIM_API_KEY задан" in status and "OPENROUTER_API_KEY НЕ ЗАДАН" in status
            assert "<mark>🔑 НЕ ЗАДАН: OPENROUTER_API_KEY</mark>" in status, "and above it all"
            assert "secret-nim-key" not in status and balanced(status)
            text = "\n".join(bot.llm_lines(7))
            assert f"🟢 {bot._short(PAID)} · <i>резерв</i>" in text and "пауза до" in text, text
            assert f"<code>{FREE}</code>" in text, "the whole link where it gets copied"
            assert text.count("ошибок подряд: 2") == 1, "a model in two chains, its failure once"
            assert "ошибок подряд: 2" in text and "последняя: 429" in text and balanced(text)
            assert "https://integrate.api.nvidia.com/v1" in text and "за 7 дн." in text
            assert "secret-nim-key" not in text
            admin, stranger = Msg(user_id=7), Msg(user_id=999)
            asyncio.run(bot.cmd_llm(admin, args("")))
            asyncio.run(bot.cmd_llm(stranger, args("")))
            assert "Модели" in admin.replies[0] and "только для админов" in stranger.replies[0]
    finally:
        cfg.model_cheap, cfg.model_smart = saved[:2]
        cfg.providers.clear()
        cfg.providers.update(saved[2])


def test_posts_flow_through_the_reserve_while_the_free_models_are_limited():
    """The pipeline end to end on chains: NIM limited the whole time, every
    post read by the paid models, and nothing the admins need to hear about
    until it has lasted."""
    feed = "chain:feed"

    async def create(link, **kw):
        if link.startswith("nim:"):
            raise api_error(429, {"error": {"message": "Rate limit exceeded"}})
        if link == "openrouter:cheap-paid":
            return stage_1_answers_all(kw)
        return answered('{"is_order": false}')

    async def go():
        drain()
        for i in range(4):
            assert await pipeline.sink(post(feed, str(i), f"нужен бот {i}", f"https://t.me/c/12/{i}"))
        worker = asyncio.create_task(pipeline.run())
        await _settle(lambda: not queued(feed))
        await _restart(worker)

    saved = cfg.model_cheap, cfg.model_smart
    cfg.model_cheap = "nim:cheap openrouter:cheap-paid"
    cfg.model_smart = "nim:smart openrouter:smart-paid"
    try:
        with chain_of(create, retry_min=0.01, retry_max=0.02) as alerts, quick_pipeline():
            asyncio.run(go())
    finally:
        cfg.model_cheap, cfg.model_smart = saved
    today = store.day()
    counts = store.stats_between(today, today)[feed]
    assert counts["dropped"] == 4 and "unparsed" not in counts, counts
    assert not any("не отвечает" in text for text in alerts), alerts


def test_calls_waiting_for_one_model_notice_another_come_back():
    """Everything down, five calls waiting. The reserve comes back first —
    credits bought — while the free model stays limited: all five go to it at
    once, instead of each sitting out another backoff of the free one."""
    state = {"paid": False}

    async def create(link, **kw):
        if link == PAID and state["paid"]:
            return answered('{"ids": []}')
        raise api_error(429, {"error": {"message": "Rate limit exceeded"}})

    async def go():
        calls = [asyncio.create_task(llm._json_call(CHAIN, "s", str(i))) for i in range(5)]
        await asyncio.sleep(0.3)
        assert not any(call.done() for call in calls)
        state["paid"] = True
        started = time.monotonic()
        await asyncio.wait_for(asyncio.gather(*calls), 5)
        return time.monotonic() - started

    with chain_of(create, retry_min=0.2, retry_max=1.0):
        took = asyncio.run(go())
    assert took < 1.5, f"{took:.2f}s: they waited in turn for the free model"


def test_a_free_model_flapping_in_front_of_a_dead_reserve_is_not_an_alert_each_time():
    """The reserve out of credits for the day, the free model limited now and
    then: one 🚨 when the chain first went out, not a 🚨 and a ✅ per flap."""
    state = {"free": False}

    async def create(link, **kw):
        if link == FREE and state["free"]:
            return answered('{"ids": []}')
        raise api_error(402, {"error": {"message": "Insufficient credits"}})

    saved = cfg.llm_alert_after
    cfg.llm_alert_after = 2
    try:
        with chain_of(create, retry_min=0.01, retry_max=0.02) as alerts:
            async def flap():
                call = asyncio.create_task(llm._json_call(CHAIN, "s", "u"))
                await asyncio.sleep(0.12)
                state["free"] = True
                await asyncio.wait_for(call, 2)
                state["free"] = False

            async def go():
                for _ in range(4):
                    await flap()

            asyncio.run(go())
    finally:
        cfg.llm_alert_after = saved
    down = [text for text in alerts if "не отвечает" in text]
    assert len(down) == 1, alerts
    assert sum("снова отвечает" in text for text in alerts) == 1, "and one ✅ for it"


def test_a_request_one_model_refused_waits_for_a_reserve_that_is_briefly_out():
    """The free model will not take this batch — too long for it — and the
    reserve is on a 429 for a moment: the batch waits that moment out rather
    than go through to stage 2 unread."""
    calls = []
    state = {"paid_limited": True}

    async def create(link, **kw):
        calls.append(link)
        if link == FREE:
            raise api_error(400, {"error": {"message": "context length exceeded"}})
        if state["paid_limited"]:
            state["paid_limited"] = False
            raise api_error(429, {"error": {"message": "Rate limit exceeded"}},
                            {"Retry-After": "0.2"})
        return answered('{"ids": [0]}')

    saved = cfg.model_cheap
    cfg.model_cheap = CHAIN
    try:
        with chain_of(create, retry_min=0.05, retry_max=1.0):
            assert asyncio.run(llm.classify(["ищу разработчика", "мем"])) == [True, False], calls
    finally:
        cfg.model_cheap = saved
    assert calls.count(PAID) == 2, calls

    # Out for longer than one try: the refusal is raised, and the post is not
    # held for the whole of the reserve's outage.
    async def reserve_out(link, **kw):
        if link == FREE:
            raise api_error(400, {"error": {"message": "context length exceeded"}})
        raise api_error(402, {"error": {"message": "Insufficient credits"}})

    with chain_of(reserve_out, retry_min=0.05, retry_max=0.1):
        started = time.monotonic()
        try:
            asyncio.run(llm._json_call(CHAIN, "s", "u"))
        except openai.BadRequestError:
            pass
        else:
            raise AssertionError("nobody could take it")
        assert time.monotonic() - started < 2, "bounded, not the reserve's whole outage"


def test_a_free_model_that_refuses_everything_is_set_aside():
    """Up, and refusing every request — a model that takes no system role, say.
    The reserve answers each time, and used to be billed for all of it with
    nobody the wiser: after three in a row it is paused like a model that is
    down, which /status shows and the stretch on the reserve counts."""
    calls = []

    async def create(link, **kw):
        calls.append(link)
        if link == FREE:
            raise api_error(400, {"error": {"message": "System role not supported"}})
        return answered('{"ids": []}')

    with chain_of(create, retry_min=5, retry_max=5):
        async def go():
            for _ in range(5):
                await llm._json_call(CHAIN, "s", "u")

        asyncio.run(go())
        assert calls.count(FREE) == 3, "paused after the third, not asked for every call"
        assert paused() == [FREE] and llm.chain_state(CHAIN)[0]["error"] == "400"
        assert CHAIN in llm._on_reserve, \
            "and the reserve carrying it all is a stretch the admins will hear about"

    # The same for a free model that never answers in JSON.
    calls.clear()

    async def prose(link, **kw):
        calls.append(link)
        return answered("yes" if link == FREE else '{"ids": []}')

    with chain_of(prose, retry_min=5, retry_max=5):
        async def go():
            for _ in range(5):
                await llm._json_call(CHAIN, "s", "u")

        asyncio.run(go())
        assert calls.count(FREE) == 3 and paused() == [FREE], calls
        assert llm.chain_state(CHAIN)[0]["error"] == "не JSON"


def test_only_the_end_of_a_thought_is_sure_to_be_there():
    """Some templates open the <think> in the prompt: the answer holds only
    its end, and the draft inside the thought is not the answer."""
    thought = 'draft:\n```json\n{"ids": [5]}\n```\nno, wait</think>\n{"ids": [1]}'
    assert llm._loads(llm._content(answered(thought))) == {"ids": [1]}


def test_providers_come_from_both_their_variables_and_names_stay_unique():
    Link = config.Link
    assert "anthropic" not in cfg.providers, "a stray *_BASE_URL alone is nobody's provider"
    one = config.links("llm:nim:foo")[0]
    assert one == Link("llm", "nim:foo") and str(one) == "llm:nim:foo", \
        "a bare model that starts like a provider keeps its llm: prefix"
    assert config.link(str(one)) == one
    assert llm._gate(one).link == one
    llm._gates.clear()
    saved = cfg.model_cheap
    try:
        os.environ["GROQ_API_KEY"] = "g"
        for spec in ("groq:llama-3.1-8b-instant", "nmi:deepseek-ai/deepseek-v4.1-flash"):
            cfg.model_cheap = spec
            try:
                config.validate()
            except SystemExit as exc:
                assert "is no provider" in str(exc) and "_BASE_URL" in str(exc), exc
            else:
                raise AssertionError(f"{spec} would go to LLM_BASE_URL as a model name")
        for fine in ("llama3:8b", "qwen/qwen3.8-27b:free", "llm:nim:foo"):
            cfg.model_cheap = fine
            config.validate()
    finally:
        os.environ.pop("GROQ_API_KEY", None)
        cfg.model_cheap = saved
    shown = config.Provider("x", "https://user:pw@gw.example/v1?api-key=zz", "", 1.0).shown_url
    assert shown == "https://gw.example/v1", "no password or key reaches a chat"


def test_a_day_that_only_drained_the_queue_still_shows_the_models():
    report = plain_all(bot.render_stats("Итоги", {}, {}, [], {}, models={"llm:nim:a": 7}))
    assert "Ни одного сообщения" in report and "Модели: всего 7" in report, report
    assert bot._tokens(999_600) == "1.0M" and bot._tokens(45_000) == "45k"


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


def test_the_first_queue_is_migrated_not_crashed_on():
    """The queue as the first fix wrote it had no stage and no order id, and
    `CREATE TABLE IF NOT EXISTS` would have left it that way: the first query
    for either column would have killed the process on every start."""
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        path = f"{tmp}/first-queue.db"
        first = sqlite3.connect(path)
        first.executescript("""
            CREATE TABLE pending (
                id INTEGER PRIMARY KEY, source TEXT NOT NULL, external_id TEXT NOT NULL,
                post TEXT NOT NULL, at INTEGER NOT NULL, UNIQUE (source, external_id));
        """)
        first.execute("INSERT INTO pending (source, external_id, post, at) VALUES (?,?,?,?)",
                      ("old:feed", "1", pipeline._dump(post("old:feed", "1", "t", "u")), store.now()))
        first.commit()
        first.close()
        with other_database(path):
            assert [r["id"] for r in store.pending(10)] == [1], "still queued, at stage 0"
            assert store.due_past_stage_1(set()) == []
            assert store.next_due(stage=1) is None


def test_vacancies_have_a_feed_of_their_own():
    """A staff vacancy in IT goes to the topics bound with /bind vacancies and
    nowhere else — not the orders' feed, not a DM — without a score or a draft:
    the team offers that employer a contractor, and neither is written for it."""
    import sqlite3
    import tempfile

    assert "vacancy" not in llm.DROP_REASONS, "delivered, out of the box"
    assert "Also yes for a vacancy" in llm.CLASSIFY_PROMPT, "so stage 1 lets them through"
    assert "вакансиям некуда идти" in "".join(bot.status_lines()), "bound nowhere: /status says"
    store.add_target(-1006, 3, "Команда / Вакансии", "vacancies")
    assert "вакансиям некуда идти" not in "".join(bot.status_lines())
    store.add_target(-1005, 7, "Команда / Заказы")
    store.add_subscriber(4243)
    try:
        assert bot._destinations("v") == [(-1006, 3)]
        assert (-1006, 3) not in bot._destinations("a") + bot._destinations("b")
        assert (-1005, 7) in bot._destinations("a")
        assert store.add_target(-1006, 3, "Команда / Вакансии", "vacancies") is False, \
            "bound so already"
        assert store.add_target(-1006, 3, "Команда / Вакансии") is True, "moved to orders"
        assert bot._destinations("v") == [] and (-1006, 3) in bot._destinations("a")
        store.add_target(-1006, 3, "Команда / Вакансии", "vacancies")

        card = bot.render(dict(ORDER, title="Python-разработчик в офис", tier="v",
                               reject="vacancy"), [])
        assert card.startswith("💼 <b>Вакансия · Python-разработчик в офис</b>"), card
        assert "Спорное" not in card and "без оценки" not in card

        source = "telegram:-1006"
        sent, asked = [], []

        async def fake_parse(context, candidate, about=""):
            data = dict(ORDER, title="Go-разработчик в штат", reject="vacancy", is_order=True,
                        description="Ищем Go-разработчика в штат, офис в Берлине, оклад.")
            return dict(data, tier=llm.tier(data, candidate))

        async def never(*a, **kw):
            asked.append(a)

        async def deliver(order_id, payload, links):
            sent.append(payload)

        saved = llm.parse, llm.score_order, llm.draft_reply, notify.deliver
        llm.parse, llm.score_order, llm.draft_reply, notify.deliver = \
            fake_parse, never, never, deliver
        try:
            asyncio.run(pipeline._handle(post(
                source, "v1", "Hiring a Go developer, full-time, on-site in Berlin.", "l")))
        finally:
            llm.parse, llm.score_order, llm.draft_reply, notify.deliver = saved
        assert [p["tier"] for p in sent] == ["v"] and asked == [], "no score, no draft"
        today = store.day()
        counted = store.stats_between(today, today)[source]
        assert counted.get("vacancies") == 1 and "maybe" not in counted, counted
        assert "rej:vacancy" not in counted, "delivered, so not among what the gate caught"

        # The same words read as an order by stage 2 the next time round: a card
        # of its own in the orders' feed, never a link on the vacancy's card,
        # which nobody reading orders ever sees. A vacancy repost still folds.
        text = "Hiring a Go developer, full-time, on-site in Berlin."
        same = dict(ORDER, title="Go-разработчик в штат", is_order=True,
                    description="Ищем Go-разработчика в штат, офис в Берлине, оклад.")
        folded = []

        async def refresh(order_id, payload, links):
            folded.append(order_id)

        # The order's card asks for a score and a draft: not of a real provider.
        saved = notify.deliver, notify.refresh, llm.score_order, llm.draft_reply
        notify.deliver, notify.refresh, llm.score_order, llm.draft_reply = \
            deliver, refresh, never, never
        try:
            for tier, n in (("a", "v2"), ("v", "v3")):
                asyncio.run(pipeline._publish(
                    dict(same, tier=tier, reject="vacancy" if tier == "v" else None),
                    post(source, n, text, f"l{n}"), dedup.fingerprint(text)))
        finally:
            notify.deliver, notify.refresh, llm.score_order, llm.draft_reply = saved
        assert [p["tier"] for p in sent] == ["v", "a"], "the order got a card of its own"
        assert len(folded) == 1 and store.get_order(folded[0])["payload"].count('"v"'), \
            "and the vacancy repost went onto the vacancy's card"

        # Verbatim, from another chat, before stage 2 is asked: the repost check
        # folds only into an order, so stage 2 reads it again.
        words = "Ищем Rust-разработчика: штат, офис в Казани, оклад, ДМС."
        reads = iter(["vacancy", None])

        async def parse_by_turn(context, candidate, about=""):
            reason = next(reads)
            data = dict(ORDER, title="Rust-разработчик", reject=reason, is_order=True,
                        description="Rust-разработчик в Казань, оклад и ДМС.",
                        dev_evidence="Rust-разработчика", stack=["Rust"], client="@kazan_hr")
            return dict(data, tier=llm.tier(data, candidate))

        saved = llm.parse, llm.score_order, llm.draft_reply, notify.deliver, notify.refresh
        llm.parse, llm.score_order, llm.draft_reply, notify.deliver, notify.refresh = \
            parse_by_turn, never, never, deliver, refresh
        try:
            asyncio.run(pipeline._handle(post(source, "r1", words, "lr1")))
            asyncio.run(pipeline._handle(post("telegram:-1007", "r2", words, "lr2")))
        finally:
            llm.parse, llm.score_order, llm.draft_reply, notify.deliver, notify.refresh = saved
        assert [p["tier"] for p in sent[2:]] == ["v", "a"], \
            "a verbatim copy read as an order is not folded into the vacancy before stage 2"

        told = []

        async def catch(text):
            told.append(text)

        saved = bot.alert, cfg.dry_run, bot._unbound_told
        bot.alert, cfg.dry_run, bot._unbound_told = catch, False, {}
        store.remove_target(-1006, 3)
        try:
            for _ in range(2):
                asyncio.run(bot.deliver(10**9, dict(ORDER, tier="v", reject="vacancy"), ["l"]))
        finally:
            bot.alert, cfg.dry_run, bot._unbound_told = saved
        assert len(told) == 1 and "/bind vacancies" in told[0], \
            "a vacancy that reaches no topic is said to the admins, once a day"
    finally:
        store.remove_target(-1006, 3)
        store.remove_target(-1005, 7)
        store.remove_subscriber(4243)

    with tempfile.TemporaryDirectory() as tmp:
        path = f"{tmp}/old.db"
        old = sqlite3.connect(path)
        old.execute("CREATE TABLE targets (chat_id INTEGER NOT NULL, thread_id INTEGER NOT NULL"
                    " DEFAULT 0, title TEXT, added_at INTEGER NOT NULL,"
                    " PRIMARY KEY (chat_id, thread_id))")
        old.execute("INSERT INTO targets VALUES (-1009, 2, 'Старая', 1)")
        old.commit()
        old.close()
        with other_database(path):
            assert [t["chat_id"] for t in store.list_targets("orders")] == [-1009], \
                "a topic bound before vacancies had a feed was an order feed"


def test_vacancies_in_russia_or_belarus_go_to_private_chats_only():
    """The team offers no contractor to an employer hiring in Russia or
    Belarus: such a vacancy goes where tier b goes, marked with the country,
    and never to the vacancies' topic. Kazakhstan and orders are untouched."""
    answer = {}

    async def fake_json_call(model, system, user, check=None):
        return dict(answer)

    def parsed(**fields) -> dict:
        answer.clear()
        answer.update({"is_order": True, "reject": "vacancy", "title": "Python-разработчик",
                       **fields})
        return asyncio.run(llm.parse((), "Ищем Python-разработчика в штат"))

    saved = llm._json_call
    llm._json_call = fake_json_call
    try:
        assert parsed(country="RU")["market"] == "РФ"
        assert parsed(country=" by ")["market"] == "Беларусь"
        for name in ("Россия", "RUS", ["KZ", "RU"]):
            assert parsed(country=name)["market"] == "РФ", f"{name}: written as a model does"
        assert "market" not in parsed(country="KZ", budget="$2000")
        assert "market" not in parsed(country="DE", budget="€5000", market="Europe"), \
            "a market of the model's own routes nothing"
        for budget in ("€4000 за рубежом", "Ruby, $3000", "200к"):
            assert "market" not in parsed(country=None, budget=budget), budget
        for budget in ("200 000 руб.", "от 250 000 ₽ на руки", "3000 бел. рублей", "RUB 90k",
                       "200000руб", "150000RUB", "100 000 RUR", "3000 BYN"):
            assert parsed(country=None, budget=budget)["market"] == "в рублях", budget
        assert "market" not in parsed(country="KZ", budget="300 000 ₽"), \
            "rubles decide only when no country is named: Kazakhstan's go to the topic"
        order = parsed(country="RU", reject=None, budget="30 000 ₽",
                       dev_evidence="Ищем Python-разработчика")
        assert order["tier"] == "a" and "market" not in order, "orders are not touched"
    finally:
        llm._json_call = saved

    store.add_target(-1006, 3, "Команда / Вакансии", "vacancies")
    store.add_subscriber(4243)
    sent, told = [], []

    async def fake_send(chat_id, thread_id, text, markup=None, silent=False):
        sent.append((chat_id, text))
        return type("M", (), {"message_id": len(sent)})()

    async def catch(text):
        told.append(text)

    saved = bot._send, bot.alert, cfg.dry_run, store.list_subscribers, bot._unbound_told
    bot._send, bot.alert, cfg.dry_run, bot._unbound_told = fake_send, catch, False, {}
    try:
        vacancy = dict(ORDER, title="Python-разработчик", tier="v", reject="vacancy")
        asyncio.run(bot.deliver(10**9, dict(vacancy, market="РФ"), ["l"]))
        chats = [c for c, _ in sent]
        assert 4243 in chats and chats == store.list_subscribers(), "private chats only"
        assert sent[0][1].startswith("💼 <b>Вакансия · РФ · Python-разработчик</b>"), sent[0][1]
        del sent[:]
        asyncio.run(bot.deliver(10**9 + 1, vacancy, ["l"]))
        assert [c for c, _ in sent] == [-1006], "any other vacancy: the topic only"
        store.list_subscribers = list
        for n in (2, 3):
            asyncio.run(bot.deliver(10**9 + n, dict(vacancy, market="Беларусь"), ["l"]))
        assert len(sent) == 1, "nobody in private, and still never the topic"
        assert len(told) == 1 and "/start" in told[0] and "/bind" not in told[0], \
            "a vacancy that reaches nobody in private is said to the admins, once a day"
    finally:
        bot._send, bot.alert, cfg.dry_run, store.list_subscribers, bot._unbound_told = saved
        store.remove_target(-1006, 3)
        store.remove_subscriber(4243)


def test_tier_b_stays_out_of_group_feeds():
    store.add_target(-1005555555555, 7, "Команда / Заказы")
    store.add_subscriber(4242)
    assert (-1005555555555, 7) in bot._destinations("a")
    assert (-1005555555555, 7) not in bot._destinations("b"), "doubtful cards never hit a feed"
    assert (4242, 0) in bot._destinations("b"), "but they do reach a private chat"
    store.remove_target(-1005555555555, 7)


def test_render():
    one = bot.render(ORDER, ["https://t.me/chat1/10"])
    assert "💰 1500$ · 🧩 Python, FastAPI, PostgreSQL" in one
    assert "</b>\n\n💰" in one and "</blockquote>\n\n👤" in one, "a blank line between blocks"
    assert "⚠️ сроки не названы" in one
    assert "<blockquote expandable>Нужно допилить" in one, "the retelling folds away"
    assert "Найдено в" not in one, "one link is the button"
    assert "💰 не указан" in bot.render(dict(ORDER, budget=None), []), "no budget is news too"
    wide = bot.render(dict(ORDER, stack=list("abcdefg"), red_flags=["x", "y"]), [])
    assert "🧩 a, b, c, d, e +2" in wide and "⚠️ x · y" in wide

    many = bot.render(ORDER, ["https://t.me/a/1", "https://t.me/b/2"])
    assert "Найдено в 2 чатах" in many

    long = bot.render(dict(ORDER, description="д" * 9000), [])
    assert len(long) <= 4096 and long.count("<blockquote") == long.count("</blockquote>"), \
        "cut before the quote, not through it"

    saved = bot.source_titles
    bot.source_titles = lambda: {"reddit:forhire": "r/forhire"}
    try:
        at = int(datetime(2026, 9, 29, 20, 28, tzinfo=config.tz()).timestamp())
        footer = bot.render(dict(ORDER, source="reddit:forhire", posted_at=at), []).split("\n")[-1]
        assert footer == "👤 @someclient · r/forhire · 🕐 29.09 20:28", footer
    finally:
        bot.source_titles = saved
    assert bot.render(dict(ORDER, title="Бот записи", role="x"), []).startswith("<b>Бот записи"), \
        "the task, and the role only on a card from before there was one"
    looped = bot.render(dict(ORDER, title="бот " * 2000, score={"n": 4}), [])
    assert looped.count("<b>") == looped.count("</b>"), "a runaway title never leaves <b> open"
    for odd in (1790700000000, "вчера", -5):
        assert "🕐" not in bot.render(dict(ORDER, posted_at=odd), []), odd

    escaped = bot.render(dict(ORDER, role="<b>inject</b>"), [])
    assert "&lt;b&gt;inject" in escaped, "user text must be HTML-escaped"

    doubtful = bot.render(dict(ORDER, tier="b", reject="vacancy"), [])
    assert "Спорное" in doubtful and "вакансия" in doubtful, "tier B must say why"
    assert "Спорное" not in one, "a clean order carries no banner"

    at = int(datetime(2026, 10, 1, 14, 32, tzinfo=config.tz()).timestamp())
    taken = bot.render(ORDER, [], {"by": 5, "name": "Ops <Team>", "at": at})
    assert taken.split("\n")[-1] == "📨 Отписано: Ops &lt;Team&gt; · 01.10 14:32", \
        "who wrote to the client, escaped, last on the card"
    assert "Отписано" not in one, "an unmarked card says nothing about it"
    assert bot.render(ORDER, [], {"by": 5, "at": "вчера"}).endswith("📨 Отписано: кто-то"), \
        "a mark with no name or an odd time still renders"
    reposted = bot.render(ORDER, [f"https://t.me/c/{i}/1" for i in range(200)], {"name": "Ops"})
    assert len(reposted) <= 4096 and "📨 Отписано: Ops" in reposted, \
        "a long run of reposts costs links before it costs who wrote"


def test_destinations_cover_threads_and_dms():
    store.add_target(-1001234567890, 42, "Команда / Заказы")
    store.add_target(-1009876543210, 0, "Группа без тем")
    store.add_subscriber(777)
    dests = bot._destinations()
    assert (-1001234567890, 42) in dests, "topic must be addressed by thread id"
    assert (-1009876543210, 0) in dests, "plain group posts with no thread id"
    assert (777, 0) in dests, "DM subscribers still get a copy"

    store.remove_target(-1001234567890, 42)
    assert (-1001234567890, 42) not in bot._destinations()


def test_stats_accumulate_per_source():
    one, two = "telegram:-1001", "reddit:forhire"
    store.bump(one, "cheap", 20)
    store.bump(one, "cheap")
    store.bump(one, "smart", 3)
    store.bump(two, "cheap", 5)
    # Process bookkeeping, must never show up as a feed.
    store.bump(store.GLOBAL, "recap")

    today = store.day()
    data = store.stats_between(today, today)
    assert data[one] == {"cheap": 21, "smart": 3}, "counters must add, not overwrite"
    assert data[two]["cheap"] == 5, "a second platform counts alongside the first"
    assert store.GLOBAL not in data, "the bookkeeping key is not feed traffic"

    store.bump_many("passed", {one: 2, two: 1})
    assert store.stats_between(today, today)[one]["passed"] == 2

    # Yesterday has no rows, so a range that excludes today must come back empty.
    assert store.stats_between(store.day(-1), store.day(-1)) == {}


def test_recap_is_claimed_once():
    assert store.claim_recap("2026-01-01") is True
    assert store.claim_recap("2026-01-01") is False, "a restart must not resend the recap"
    assert store.claim_recap("2026-01-02") is True


def test_render_stats():
    data = {"telegram:-1001": {"seen": 40, "cheap": 40, "passed": 6, "smart": 6, "orders": 2,
                               "maybe": 3, "pitched": 2, "dupes": 1, "dropped": 2,
                               "rej:not_dev": 2, "rej:digest": 1},
            "reddit:forhire": {"seen": 9, "cheap": 9, "passed": 0, "smart": 0,
                               "rej:not_dev": 4}}
    reports = bot.render_stats(
        "Итоги", data, {"telegram:-1001": "Фриланс <чат>"}, [ORDER, OTHER], {}
    )
    text = plain_all(reports)

    assert "Фриланс <чат>" in text, "blocks carry plain strings, no markup to escape"
    assert "reddit:forhire" in text, "a source with no title falls back to its key"
    assert len(reports) == 3, "the totals, then a message per platform"
    assert "figma 1" in text.lower(), "top stack comes from the period's orders"
    assert "спорных 3" in text and "мимо 2" in text, "the new counters show up in the summary"
    assert "отписали 2" in text, "and how many orders somebody wrote to"
    assert "Отписали" in bot._plain(reports[1]), "a column of its own in the platform's table"
    assert "не разработка · 6" in text, "reject reasons are summed across sources"
    overview = bot._plain(reports[0])
    assert "Итого: прочитано 49 · разобрано 6" in overview and "Не в ленте: дублей 1 · мимо 2" \
        in overview, "the funnel in one line, what stayed out of the feeds in the next"
    assert "Возможно потеряны" not in overview, "and the losses only when there are any"
    lost = bot._plain(bot.render_stats("x", {"t:1": {"seen": 3, "unparsed": 1, "failed": 2}},
                                       {}, [], {})[0])
    assert "⚠️ Возможно потеряны: не разобрано 1 · не доставлено 2" in lost, lost

    # The wire format is what Telegram validates, so build it here too.
    from aiogram.types import InputRichMessage
    for blocks in reports:
        assert InputRichMessage(blocks=blocks).model_dump(exclude_none=True)["blocks"][0]["size"] == 2

    empty = bot.render_stats("x", {}, {}, [], {})
    assert len(empty) == 1 and len(bot._plain(empty[0])) < 200, "empty period stays short"


def plain_all(reports: list[list]) -> str:
    return "\n\n".join(bot._plain(blocks) for blocks in reports)


# --- the multi-platform seams ------------------------------------------------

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


def test_seen_survives_the_move_to_source_keys():
    """The migration that matters: without it, the first start after the upgrade
    replays every message still in the ledger into the feed."""
    import sqlite3
    import tempfile

    today = store.day()
    with tempfile.TemporaryDirectory() as tmp:
        path = f"{tmp}/legacy.db"
        legacy = sqlite3.connect(path)
        legacy.executescript(LEGACY_SCHEMA)
        legacy.execute("INSERT INTO seen VALUES (?,?,?)", (-1001234, 42, store.now()))
        legacy.execute("INSERT INTO stats VALUES (?,?,?,?)", (today, -1001234, "seen", 7))
        legacy.execute("INSERT INTO stats VALUES (?,?,?,?)", ("2026-01-01", 0, "recap", 1))
        legacy.commit()
        legacy.close()

        with other_database(path):
            assert store.claim("telegram:-1001234", "42") is False, \
                "an already-processed message must not be delivered a second time"
            assert store.claim("telegram:-1001234", "43") is True, "new ones still get through"
            assert store.stats_between(today, today)["telegram:-1001234"]["seen"] == 7, \
                "yesterday's numbers survive under the new key"
            assert store.claim_recap("2026-01-01") is False, \
                "and so does the bookkeeping row that stops a recap being sent twice"
            # Running it again must change nothing.
            store.connect()
            assert store.claim("telegram:-1001234", "42") is False


def test_registry_builds_a_platform_named_only_in_the_configuration():
    """Adding a platform is a package plus a word in SOURCES — the core never
    names one, so this is the test that keeps that true."""
    built = registry.load(["telegram", "reddit"])
    assert [s.name for s in built] == ["telegram", "reddit"]
    assert isinstance(built[0], reader.TelegramSource)
    assert isinstance(built[1], reddit.RedditSource)

    # Reports merge across platforms, and a source with nothing to say is skipped.
    with subreddits("forhire"):
        assert registry.titles(built)["reddit:forhire"] == "r/forhire"
        assert any("r/forhire" in line for line in registry.describe(built)["reddit"])
    assert registry.legend(built)["reddit"], "the /list footnotes come from the sources too"
    assert registry.describe([object()]) == {}, "describe() is optional"

    try:
        registry.load(["hackernews"])
    except SystemExit as exc:
        assert "hackernews" in str(exc), "the message must name the missing adapter"
    else:
        raise AssertionError("an unknown source must not start silently")


def test_one_source_failing_leaves_the_others_alone():
    """The whole point of the supervisor: an expired session or a Reddit outage
    is that source's problem and nobody else's."""
    runs = {"bad": 0, "good": 0}

    class Bad:
        name = "bad"

        async def run(self, sink):
            runs["bad"] += 1
            raise RuntimeError("provider is down")

    class Good:
        name = "good"

        async def run(self, sink):
            runs["good"] += 1
            while True:
                await asyncio.sleep(0.01)

    async def go():
        tasks = [asyncio.create_task(registry.supervise(s, None)) for s in (Bad(), Good())]
        await asyncio.sleep(0.2)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    quiet = logging.getLogger("src.tgparser.core.registry")
    level, registry.RESTART_MIN = quiet.level, 0.01
    quiet.setLevel(logging.CRITICAL)
    try:
        asyncio.run(go())
    finally:
        quiet.setLevel(level)
        registry.RESTART_MIN = 5.0

    assert runs["bad"] > 1, "a crashed source is restarted"
    assert runs["good"] == 1, "and the healthy one is never touched"


def test_core_never_imports_a_platform():
    """The boundary, checked rather than trusted. registry.py resolves adapters
    by name at runtime, which is exactly why no import here names one."""
    core = pathlib.Path(__file__).parent / "src" / "tgparser" / "core"
    platform = re.compile(r"^\s*(?:from|import)\s+(telethon|aiogram|aiohttp|openai\.)", re.M)
    upward = re.compile(r"^\s*from\s+\.\.(sources|delivery)", re.M)
    for module in sorted(core.glob("*.py")):
        text = module.read_text()
        assert not platform.search(text), f"a platform SDK leaked into core/{module.name}"
        assert not upward.search(text), f"core/{module.name} imports downwards into an adapter"


# --- reddit ------------------------------------------------------------------

# One `/r/forhire+slavelabour/new.rss`, trimmed to two entries and otherwise as
# Reddit writes it: the body escaped twice, `updated` later than `published`,
# the feed's own category naming the whole multireddit and each entry's naming
# the one subreddit it came from.
FEED = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:media="http://search.yahoo.com/mrss/">
<category term="forhire+slavelabour" label="r/forhire+slavelabour"/>
<updated>2026-09-19T08:31:00+00:00</updated>
<id>/r/forhire+slavelabour/new/.rss</id>
<link rel="self" href="https://www.reddit.com/r/forhire+slavelabour/new.rss" type="application/atom+xml"/>
<title>newest submissions : forhire+slavelabour</title>
<entry>
  <author><name>/u/someclient</name><uri>https://www.reddit.com/user/someclient</uri></author>
  <category term="forhire" label="r/forhire"/>
  <content type="html">&lt;!-- SC_OFF --&gt;&lt;div class="md"&gt;&lt;p&gt;Need a REST API &amp;amp; a small admin panel.&lt;/p&gt; &lt;p&gt;Budget 2000 USD.&lt;br/&gt; DM me.&lt;/p&gt;&lt;/div&gt;&lt;!-- SC_ON --&gt;</content>
  <id>t3_1abc2de</id>
  <link href="https://www.reddit.com/r/forhire/comments/1abc2de/hiring_django_dev/"/>
  <updated>2026-09-19T09:00:00+00:00</updated>
  <published>2026-09-19T08:30:00+00:00</published>
  <title>[Hiring] Django dev for a 3-week build</title>
</entry>
<entry>
  <author><name>/u/otherclient</name></author>
  <category term="slavelabour" label="r/slavelabour"/>
  <content type="html">&lt;div class="md"&gt;&lt;p&gt;Нужен бот с оплатой. $50.&lt;/p&gt;&lt;/div&gt;</content>
  <id>t3_zz9top</id>
  <link href="https://www.reddit.com/r/slavelabour/comments/zz9top/task_telegram_bot/"/>
  <updated>2026-09-19T08:31:00+00:00</updated>
  <published>2026-09-19T08:31:00+00:00</published>
  <title>[TASK] Telegram bot</title>
</entry>
</feed>
"""


class FakeFeed:
    """rss.Reddit, minus Reddit. Its retries are tested separately. A list is
    the whole listing, served a page at a time the way Reddit serves it: `after`
    an entry that is not in it is an empty page."""

    url = "https://www.reddit.com/r/forhire+slavelabour/new.rss"

    def __init__(self, outcome, errors=None):
        self.outcome = outcome
        self.subreddits = ()
        self.asked: list[tuple[str, ...]] = []
        self.after: list[str] = []
        # What rss.Reddit counts per failed attempt, retries included.
        self.errors = Counter(errors or {})

    async def entries(self, after=""):
        self.asked.append(self.subreddits)
        self.after.append(after)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        ids = [row.get("id") for row in self.outcome]
        if after and after not in ids:
            return []
        start = ids.index(after) + 1 if after else 0
        return self.outcome[start:start + reddit.LIMIT]


@contextlib.contextmanager
def subreddits(*names: str, at: int = 0):
    """The subreddit list for the length of one test, put back afterwards —
    the whole file shares one database. `at` is when they were added, which is
    also the floor a post has to be newer than."""
    saved = reddit_store.subreddits()
    conn = store.conn()
    conn.execute("DELETE FROM reddit_subs")
    conn.commit()
    for name in names:
        reddit_store.add(name, at)
    try:
        yield
    finally:
        conn.execute("DELETE FROM reddit_subs")
        conn.commit()
        for name, added_at in saved.items():
            reddit_store.add(name, added_at)


def iso(at: float) -> str:
    return datetime.fromtimestamp(at, UTC).isoformat()


def recent(rows: list[dict], age: int = 60) -> list[dict]:
    """Feed rows re-dated to `age` seconds ago. The fixture's own dates fall
    behind the clock, and a poll skips anything older than REDDIT_MAX_AGE."""
    return [dict(row, created_utc=iso(time.time() - age)) for row in rows]


def drain() -> list[Post]:
    """Everything the sources queued, taken off the queue as the pipeline would."""
    rows = store.pending(10**6)
    store.done(row["id"] for row in rows)
    return [pipeline._load(row["post"]) for row in rows]


def test_reddit_reads_an_entry_the_way_reddit_writes_one():
    rows = rss.parse(FEED)
    assert len(rows) == 2, "every entry in the feed, and nothing but the entries"

    p = reddit.normalize(rows[0])
    assert p.source == "reddit:forhire" and p.platform == "reddit"
    assert p.external_id == "1abc2de", "the t3_ kind prefix is not part of the id"
    assert p.text.startswith("[Hiring] Django dev"), "on r/forhire the title carries the tag"
    assert "admin panel" in p.text, "and the body carries the task"
    assert "Need a REST API & a small admin panel" in p.text, \
        "the feed escapes the client's own & a second time; both passes have to come off"
    assert "<p>" not in p.text and "&lt;" not in p.text, "the html is markup, not text"
    assert "USD.\nDM me." in p.text, "a <br> is a line, not a word boundary that vanishes"
    assert p.author == "u/someclient", "the feed spells it /u/someclient"
    assert p.created_at == 1789806600, "published — when the post was written"
    assert p.created_at != 1789808400, "not updated, which moves when it is edited"
    assert p.url == "https://www.reddit.com/r/forhire/comments/1abc2de/hiring_django_dev/"
    assert p.context == (), "a submission has no preceding chatter"
    assert p.raw is rows[0], "the entry is kept whole for debugging"


def test_reddit_splits_a_multireddit_across_sources():
    """One request covers every subreddit, so the source has to come from the
    entry. Taking it from the list asked for would file r/slavelabour's posts
    under r/forhire and make the per-feed statistics meaningless."""
    posts = [reddit.normalize(row, "forhire") for row in rss.parse(FEED)]
    assert [p.source for p in posts] == ["reddit:forhire", "reddit:slavelabour"]

    with subreddits("forhire", "slavelabour"):
        assert reddit.RedditSource().titles() == {
            "reddit:forhire": "r/forhire", "reddit:slavelabour": "r/slavelabour",
        }, "both feeds are named in the reports, not the multireddit as one thing"
        assert len(reddit.RedditSource().describe()) == 2


def test_reddit_feeds_the_same_queue_as_telegram():
    """The interface check: a Reddit poll lands in the one queue, deduped by
    the core, with repeats already gone."""
    rows = recent(rss.parse(FEED))
    source = reddit.RedditSource()

    async def go():
        await source._poll(FakeFeed([*rows, dict(rows[0])]), pipeline.sink)
        return drain()

    with subreddits("forhire", "slavelabour"):
        drained = asyncio.run(go())
        assert [(p.source, p.external_id) for p in drained] == [
            ("reddit:forhire", "1abc2de"), ("reddit:slavelabour", "zz9top"),
        ], "the repeated entry is claimed only once"

        # Throttling is the one failure that is certain to happen. It costs one
        # interval, not the adapter.
        asyncio.run(source._poll(FakeFeed(rss.RedditError("HTTP 429: slow down")), pipeline.sink))

        # A subreddit that is gone is not something the next interval will fix, so
        # it goes up to the supervisor instead of being asked for every five minutes.
        try:
            asyncio.run(source._poll(FakeFeed(rss.RedditFatal("HTTP 404")), pipeline.sink))
        except rss.RedditFatal:
            pass
        else:
            raise AssertionError("a fatal Reddit error must reach the supervisor")


def test_reddit_skips_what_is_not_an_order_post():
    assert reddit.normalize({"dataType": "comment", "id": "c1", "body": "good luck"}) is None, \
        "a comment is an answer to an order, not one"
    assert reddit.normalize({"dataType": "post", "id": "p1", "title": "", "body": ""}) is None, \
        "an empty post is dropped exactly as an empty Telegram message is"
    assert reddit.normalize({"dataType": "post", "title": "x", "body": "y"}) is None, \
        "an entry with no id at all cannot be claimed, so it is not delivered"

    # An entry whose id is only in its link, and one whose link is relative.
    from_url = reddit.normalize({
        "title": "[Hiring] Rust", "body": "x",
        "url": "https://www.reddit.com/r/forhire/comments/zz9top/hiring_rust/",
    })
    assert from_url.external_id == "zz9top", "the id is recovered from the permalink"
    assert from_url.source == "reddit:forhire", "and so is the subreddit"
    relative = reddit.normalize({
        "title": "[Hiring] Go", "body": "x", "permalink": "/r/forhire/comments/ab12cd/x/",
    })
    assert relative.url == "https://www.reddit.com/r/forhire/comments/ab12cd/x/"


def test_reddit_links_to_the_thread_not_to_the_client_s_site():
    """On a link submission the outbound target ends up in `url` and the thread
    in `permalink`. The thread is the one the operator can answer in, and the
    one `orders.links` compares for identity."""
    p = reddit.normalize({
        "dataType": "post", "id": "lk99", "title": "[Hiring] Shopify work",
        "body": "details on our site",
        "url": "https://example.com/careers",
        "permalink": "/r/forhire/comments/lk99/hiring_shopify_work/",
        "subreddit": "forhire",
    })
    assert p.url == "https://www.reddit.com/r/forhire/comments/lk99/hiring_shopify_work/"


def test_reddit_keeps_rows_whose_kind_it_does_not_recognise():
    """An allow-list of type labels silently dropped every row the moment the
    transport changed, and a stored `raw` from an older run is replayed here."""
    assert reddit.normalize(
        {"dataType": "t3", "id": "x1", "title": "[Hiring] Go", "body": "y"}, "forhire"
    ), "an unfamiliar label for a post is not a reason to throw it away"
    assert reddit.normalize(
        {"type": "reddit-post", "id": "x2", "title": "[Hiring]", "body": "y"}, "forhire"
    )
    assert reddit.normalize({"id": "x4", "title": "[Hiring]", "body": "y"}) is None, \
        "nor is `reddit:` with no subreddit behind it a feed anybody could name"
    # Comments and profiles are still refused, whatever they are spelled like.
    for kind in ("comment", "reddit-comment", "user", "community"):
        row = {"dataType": kind, "id": "x3", "title": "t", "body": "b"}
        assert reddit.normalize(row) is None, kind


def test_reddit_asks_for_one_listing_within_reddit_s_own_ceiling():
    """100 entries is 44.9h of the two busiest job subreddits and ~9h of ten of
    them — deep enough that a five-minute poll never reaches the end of one."""
    api = rss.Reddit(("forhire", "slavelabour"), user_agent="ua", limit=500)
    assert api.url == "https://www.reddit.com/r/forhire+slavelabour/new.rss", \
        "several subreddits are one request, not one each"
    api.subreddits = ("forhire", "slavelabour", "jobbit")
    assert api.url.endswith("/r/forhire+slavelabour+jobbit/new.rss"), \
        "and the list can change under a session that is already open"
    assert api._params["limit"] == str(rss.MAX_LIMIT), "100 is all Reddit serves"
    assert reddit.USER_AGENT, "Reddit throttles a caller with no User-Agent hardest"

    saved = reddit.LIMIT
    reddit.LIMIT = 500
    try:
        reddit.RedditSource().validate()
    except SystemExit:
        pass
    else:
        raise AssertionError("a limit Reddit will not serve is refused, not clamped in silence")
    finally:
        reddit.LIMIT = saved

    # What an .env written for the one-request poll may still say: a small page
    # only costs requests, a poll a minute leaves /add no turn. Read as the least
    # that works, with a word in the log — never a bot that will not start.
    warned = []
    saved = reddit._LIMIT_SET, reddit._INTERVAL_SET, reddit.log.warning
    reddit._LIMIT_SET, reddit._INTERVAL_SET = 20, 60.0
    reddit.log.warning = lambda msg, *a: warned.append(msg % a)
    try:
        reddit.RedditSource().validate()
    finally:
        reddit._LIMIT_SET, reddit._INTERVAL_SET, reddit.log.warning = saved
    assert any("REDDIT_LIMIT=20" in w for w in warned), warned
    assert any("REDDIT_INTERVAL=60" in w for w in warned), warned
    assert reddit.LIMIT >= reddit.MIN_LIMIT and reddit.INTERVAL >= 150


def test_reddit_tells_a_wait_from_a_dead_end():
    class Resp:
        def __init__(self, status, headers=None):
            self.status, self.headers = status, headers or {}

    rss.Reddit._raise_for_status(Resp(200), "")  # a good response raises nothing

    for status in (408, 429, 500, 503):
        try:
            rss.Reddit._raise_for_status(Resp(status), "busy")
        except rss.RedditFatal as exc:
            raise AssertionError(f"HTTP {status} is worth retrying") from exc
        except rss.RedditError:
            pass
        else:
            raise AssertionError(f"HTTP {status} must not pass as success")

    for status in (400, 401, 403, 404):
        try:
            rss.Reddit._raise_for_status(Resp(status), "nope")
        except rss.RedditFatal:
            pass
        else:
            raise AssertionError(f"HTTP {status} must not be retried")

    try:
        rss.Reddit._raise_for_status(Resp(429, {"Retry-After": "12"}), "slow down")
    except rss.RedditError as exc:
        assert exc.retry_after == 12.0, "Reddit knows its own throttle better than our backoff"

    try:
        rss.Reddit._raise_for_status(Resp(429, {"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}), "")
    except rss.RedditError as exc:
        assert getattr(exc, "retry_after", None) is None, \
            "a date is not a count of seconds, and must fall back to our backoff"


def test_reddit_retries_a_wait_and_stops_at_a_dead_end():
    api = rss.Reddit(("forhire",), user_agent="ua", retries=2)
    attempts = []

    async def flaky(after=""):
        attempts.append(1)
        if len(attempts) < 3:
            raise rss.RedditError("HTTP 429")
        return FEED

    api._attempt = flaky
    base, rss.RETRY_BASE = rss.RETRY_BASE, 0.001
    try:
        assert [row["id"] for row in asyncio.run(api.entries())] == ["t3_1abc2de", "t3_zz9top"]
        assert len(attempts) == 3, "a throttled listing is asked for again, not given up on"

        fatal = []

        async def dead(after=""):
            fatal.append(1)
            raise rss.RedditFatal("HTTP 404")

        api._attempt = dead
        try:
            asyncio.run(api.entries())
        except rss.RedditFatal:
            pass
        else:
            raise AssertionError("a fatal error must not be swallowed")
        assert fatal == [1], "a subreddit that is gone is asked about once, not three times"

        always = []

        async def down(after=""):
            always.append(1)
            raise rss.RedditError("HTTP 503")

        api._attempt = down
        try:
            asyncio.run(api.entries())
        except rss.RedditFatal as exc:
            raise AssertionError("an outage is not a configuration error") from exc
        except rss.RedditError:
            pass
        assert len(always) == 3, "the first try plus rss.RETRIES"
    finally:
        rss.RETRY_BASE = base


def test_reddit_retries_a_body_that_is_not_a_feed():
    """Reddit answers 200 with a page of its own when it would rather not serve
    the listing. A block page that happens to be well-formed used to read as a
    subreddit with nothing new in it — quietly, and for ever."""
    for body in ("<html><body>whoa there, pardner</body></html>", "<!doctype html><p>nope"):
        try:
            rss.parse(body)
        except rss.RedditFatal as exc:
            raise AssertionError("a bad body is the same request again, not a dead end") from exc
        except rss.RedditError:
            pass
        else:
            raise AssertionError(f"{body[:20]!r} is not an empty feed")

    empty = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"><title>newest submissions</title></feed>"""
    assert rss.parse(empty) == [], "a subreddit with nothing new in it is not an error"


def test_reddit_keeps_the_budget_a_client_typed_as_less_than():
    """`<` and `>` reach the feed escaped, and taking the entities off before
    the tags makes them indistinguishable from markup: the tag pattern then ate
    "<$500, need >" whole and delivered a shorter post that read as normal."""
    body = rss.plain('<div class="md"><p>Budget &lt;$500, need &gt;2 yrs, R&amp;D.</p></div>')
    assert body == "Budget <$500, need >2 yrs, R&D.", body


def test_reddit_cuts_its_own_signature_off_a_post():
    """Reddit closes every entry with who posted it and to which subreddit. A
    post a client puts up in several subreddits differs only in that line, so
    with it in the text the hash that folds a verbatim repost before stage 2
    never matched: each copy was billed again and sent as a card of its own."""
    def entry(sub: str, post_id: str, user: str, body: str) -> str:
        thread = f"https://www.reddit.com/r/{sub}/comments/{post_id}/telegram_bot/"
        content = (
            f'{body} &#32; submitted by &#32; <a href="https://www.reddit.com/user/{user}">'
            f' /u/{user} </a> &#32; to &#32; <a href="https://www.reddit.com/r/{sub}/">'
            f' r/{sub} </a> <br/> <span><a href="{thread}">[link]</a></span> &#32;'
            f' <span><a href="{thread}">[comments]</a></span>')
        return (f'<entry><author><name>/u/{user}</name></author>'
                f'<category term="{sub}" label="r/{sub}"/>'
                f'<content type="html">{html.escape(content)}</content>'
                f'<id>t3_{post_id}</id><link href="{thread}"/>'
                f'<published>2026-09-19T08:30:00+00:00</published>'
                f'<title>[Hiring] Telegram bot with payments</title></entry>')

    body = ('<!-- SC_OFF --><div class="md"><p>Need a Telegram bot with payments.'
            ' Budget $300.</p></div><!-- SC_ON -->')
    feed = ('<feed xmlns="http://www.w3.org/2005/Atom">'
            + entry("forhire", "1sig001", "someclient", body)
            + entry("slavelabour", "1sig002", "reposter", body)
            + entry("forhire", "1sig003", "linker", "")
            + "</feed>")
    first, copy, link_only = (reddit.normalize(row) for row in rss.parse(feed))
    assert first.text.endswith("Budget $300."), first.text
    assert "submitted by" not in first.text and "[comments]" not in copy.text
    assert first.author == "u/someclient", "who posted it is kept where it belongs"
    assert first.source != copy.source
    assert dedup.fingerprint(first.text) == dedup.fingerprint(copy.text), \
        "the same post in another subreddit is the same message, and hashes as one"
    assert link_only.text == "[Hiring] Telegram bot with payments", \
        "a post with no body of its own is its title"

    quoted = "I was submitted by /u/x to r/y once.\nStill need a bot."
    assert rss.unsigned(quoted) == quoted, "only the closing line is Reddit's"
    assert rss.unsigned("Need a bot.\n\nsubmitted by    /u/[deleted]\n[link]   [comments]") \
        == "Need a bot.", "a deleted account, and a feed of one subreddit with no `to r/…`"


def test_reddit_takes_the_thread_link_not_a_media_one():
    """A post with video carries its manifest as a second <link>, and the
    operator can answer in a thread but not in a DASH manifest."""
    feed = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
<entry>
  <link rel="enclosure" href="https://v.redd.it/abc123/DASH.mpd" type="application/dash+xml"/>
  <link href="https://www.reddit.com/r/forhire/comments/vid01/hiring_video_editor/"/>
  <id>t3_vid01</id>
  <title>[Hiring] Video editor</title>
  <content type="html">&lt;div class="md"&gt;&lt;p&gt;Edit this, 10 min.&lt;/p&gt;&lt;/div&gt;</content>
  <category term="forhire" label="r/forhire"/>
  <published>2026-09-19T08:30:00+00:00</published>
  <author><name>/u/vidclient</name></author>
</entry>
</feed>"""
    p = reddit.normalize(rss.parse(feed)[0])
    assert p.url == "https://www.reddit.com/r/forhire/comments/vid01/hiring_video_editor/"


def test_reddit_files_one_subreddit_under_one_key_whatever_the_capitals():
    """The feed spells a subreddit the way its owner capitalised it and the
    configuration spells it however it was typed. Two spellings would be two
    claim keys for one post, and a /list entry /stats never files under."""
    for typed in ("r/ProgrammingBuddies", "/r/ProgrammingBuddies/", "reddit:ProgrammingBuddies",
                  "https://old.reddit.com/r/ProgrammingBuddies/comments/x/"):
        assert reddit._subreddit_name(typed) == "programmingbuddies", typed
    p = reddit.normalize({
        "id": "t3_cs01", "title": "[Hiring] Go", "body": "x",
        "subreddit": "ProgrammingBuddies",
        "permalink": "/r/ProgrammingBuddies/comments/cs01/x/",
    })
    assert p.source == "reddit:programmingbuddies"
    from_link = reddit.normalize({
        "id": "t3_cs02", "title": "[Hiring] Go", "body": "x",
        "permalink": "/r/ProgrammingBuddies/comments/cs02/x/",
    })
    assert from_link.source == "reddit:programmingbuddies", "and the same from the link alone"


def test_reddit_waits_as_long_as_reddit_asks():
    """Retry-After has to beat our own backoff — it knows about the throttle
    and the backoff does not — and without one the wait has to grow."""
    class Clock:
        def __init__(self):
            self.waits = []

        async def sleep(self, seconds):
            self.waits.append(seconds)

    def waits_for(exc):
        api = rss.Reddit(("forhire",), user_agent="ua", retries=3)

        async def down(after=""):
            raise exc

        api._attempt = down
        clock = Clock()
        # rss reaches for asyncio only to sleep, so this is the whole clock.
        saved, rss.asyncio = rss.asyncio, clock
        try:
            asyncio.run(api.entries())
        except rss.RedditError:
            pass
        finally:
            rss.asyncio = saved
        return clock.waits

    throttled = rss.RedditError("HTTP 429")
    throttled.retry_after = 12.0
    assert waits_for(throttled) == [12.0, 12.0, 12.0], "Reddit's own number, every attempt"
    assert waits_for(rss.RedditError("HTTP 503")) == [
        rss.RETRY_BASE, rss.RETRY_BASE * 2, rss.RETRY_BASE * 4,
    ], "and without one, a wait that grows instead of a hammer"


def test_reddit_takes_its_wait_from_the_rate_limit_when_there_is_no_retry_after():
    """The anonymous budget production landed in answers `x-ratelimit-used: 1`,
    `x-ratelimit-remaining: 0.0`, `x-ratelimit-reset: 22` — and no Retry-After
    at all. Without reading the reset, every retry fell inside the window
    Reddit was still counting, and the throttle turned into the anti-bot wall."""
    class Resp:
        def __init__(self, status, headers=None):
            self.status, self.headers = status, headers or {}

    def wait_for(headers):
        try:
            rss.Reddit._raise_for_status(Resp(429, headers), "slow down")
        except rss.RedditError as exc:
            return getattr(exc, "retry_after", None)
        raise AssertionError("HTTP 429 must not pass as success")

    assert wait_for({"x-ratelimit-reset": "22"}) == 22.0, \
        "Reddit says how long its own window has left, and 22s is longer than our backoff"
    assert wait_for({"Retry-After": "7", "x-ratelimit-reset": "22"}) == 7.0, \
        "Retry-After still wins: it is about this request, the reset is about the window"
    assert wait_for(
        {"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT", "x-ratelimit-reset": "22"}
    ) == 22.0, "a date is not a count of seconds, and the reset beside it is"
    assert wait_for({"x-ratelimit-reset": "-3"}) == 0.0, \
        "clamped at both ends, or a bad header turns the backoff into a spin"
    assert wait_for({"x-ratelimit-reset": "99999"}) == 99999.0, \
        "not clamped down to RETRY_MAX: a wait we cannot honour stops the retries"
    assert wait_for({"x-ratelimit-reset": "soon"}) is None, \
        "and nonsense falls back to our own backoff"
    assert rss.RETRY_BASE >= 22.0, \
        "the backoff has to outlast the throttle window even when Reddit names neither"


def test_reddit_does_not_knock_inside_a_window_reddit_named():
    """A Retry-After longer than RETRY_MAX used to be clamped down to it and
    retried anyway — a request inside the window Reddit had just asked us to sit
    out, which is the escalation from 429 to the anti-bot 403 all over again.
    The adapter's interval is what covers a wait that long."""
    slept, calls = [], []

    class Resp:
        status, headers = 429, {"Retry-After": "600"}

        async def text(self):
            return "slow down"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    class Session:
        def get(self, url, params=None, **kw):
            calls.append(url)
            return Resp()

    async def go():
        api = rss.Reddit(["forhire"], user_agent="ua")
        api._session = Session()
        try:
            await api.entries()
        except rss.RedditError as exc:
            return str(exc)
        raise AssertionError("HTTP 429 must not pass as success")

    saved = asyncio.sleep

    async def no_sleep(seconds, *a, **kw):
        slept.append(seconds)
        await saved(0)

    asyncio.sleep = no_sleep
    try:
        message = asyncio.run(go())
    finally:
        asyncio.sleep = saved

    assert len(calls) == 1, f"one attempt, not a retry inside the ban: {calls}"
    assert slept == [], f"and not a single backoff pretending 600s fits in 120: {slept}"
    assert "1 attempts" in message, f"the log says what was actually tried: {message}"


def test_reddit_tells_the_anti_bot_wall_from_a_subreddit_that_is_gone():
    """Both are 403. The wall is Reddit's own HTML page and clears the way a
    throttle does; a private, banned or misspelled subreddit refuses in JSON.
    Retrying every 403 would hide a misspelled subreddit for ever."""
    class Resp:
        def __init__(self, status, headers=None):
            self.status, self.headers = status, headers or {}

    for body in (
        "<!doctype html><html><body class=theme-beta><h1>whoa there</h1></body></html>",
        "<body class=theme-beta>blocked",
        "  \n<html><head>",
    ):
        try:
            rss.Reddit._raise_for_status(Resp(403), body)
        except rss.RedditFatal as exc:
            raise AssertionError("the anti-bot page is a wait, not a dead end") from exc
        except rss.RedditError:
            pass
        else:
            raise AssertionError("HTTP 403 must not pass as success")

    for body in ('{"reason": "private", "error": 403}', "Forbidden", ""):
        try:
            rss.Reddit._raise_for_status(Resp(403), body)
        except rss.RedditFatal:
            pass
        else:
            raise AssertionError(f"{body[:20]!r} is a dead end, not something to retry for ever")


def test_reddit_keeps_its_interval_across_a_restart():
    """A fatal reaches the supervisor on purpose, and the supervisor restarts
    the source in five seconds. run() polled before its first sleep, so the
    pair of them asked Reddit the same refused question every five seconds and
    REDDIT_INTERVAL never arrived once."""
    polls = []

    class Api:
        url = "https://www.reddit.com/r/forhire/new.rss"

        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def entries(self, after=""):
            polls.append(asyncio.get_running_loop().time())
            raise rss.RedditFatal("HTTP 404")

    async def one_run(source):
        # Exactly what supervise() sees, minus the logging.
        with contextlib.suppress(rss.RedditFatal):
            await source.run(None)

    async def go():
        source = reddit.RedditSource()
        started = asyncio.get_running_loop().time()
        await one_run(source)
        assert polls[0] - started < reddit.INTERVAL, \
            "a cold start reads the feed at once, not one interval from now"
        await asyncio.sleep(0.01)  # the supervisor's restart delay, shortened
        await one_run(source)

    saved_api, saved_interval = reddit.Reddit, reddit.INTERVAL
    reddit.Reddit, reddit.INTERVAL = Api, 0.2
    try:
        with subreddits("forhire"):
            asyncio.run(go())
    finally:
        reddit.Reddit, reddit.INTERVAL = saved_api, saved_interval

    assert len(polls) == 2, polls
    assert polls[1] - polls[0] >= 0.2, \
        f"a restart after a fatal must not poll again inside the interval: {polls[1] - polls[0]:.3f}s"


def test_reddit_says_when_a_subreddit_never_shows_up():
    """The one silent failure left now that there is no second transport: a
    member of a multireddit that went private or got banned after it was added
    contributes nothing while the others keep `%d new of %d fetched` looking
    perfectly healthy."""
    warnings = []
    saved_warn = reddit.log.warning
    reddit.log.warning = lambda msg, *args: warnings.append(msg % args)
    try:
        with subreddits("forhire", "typosub"):
            source = reddit.RedditSource()
            asyncio.run(source._poll(FakeFeed(recent(rss.parse(FEED))), pipeline.sink))
            assert not source._checked and not any("typosub" in w for w in warnings), \
                "one page is half an hour of two hundred subreddits: too soon to say"
            source._since -= reddit.MISSING_AFTER
            asyncio.run(source._poll(FakeFeed(recent(rss.parse(FEED))), pipeline.sink))
            assert any("typosub" in line for line in warnings), warnings
            assert not any("forhire" in line for line in warnings), warnings
            assert source._checked, "asked once, a day in"

            warnings.clear()
            asyncio.run(source._poll(FakeFeed(recent(rss.parse(FEED))), pipeline.sink))
            assert not warnings, "and not again every five minutes, which nobody reads"
    finally:
        reddit.log.warning = saved_warn
        drain()


def test_a_migration_killed_half_way_starts_over():
    """A crash between the rename and the copy used to leave the database
    looking unmigrated-but-empty, and the next start replayed the whole backlog
    into the feed. The rename has to be undone, not skipped."""
    import sqlite3
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        path = f"{tmp}/interrupted.db"
        legacy = sqlite3.connect(path)
        legacy.executescript(LEGACY_SCHEMA)
        legacy.executemany("INSERT INTO seen VALUES (?,?,?)",
                           [(-1005, i, store.now()) for i in range(30)])
        # Exactly what a SIGKILL after `ALTER TABLE seen RENAME TO seen_v1`
        # leaves behind, with a partial copy in the new table.
        legacy.execute("ALTER TABLE seen RENAME TO seen_v1")
        legacy.execute("CREATE TABLE seen (source TEXT, external_id TEXT, at INTEGER)")
        legacy.execute("INSERT INTO seen VALUES ('telegram:-1005','0',?)", (store.now(),))
        legacy.commit()
        legacy.close()

        with other_database(path):
            replayed = [i for i in range(30) if store.claim("telegram:-1005", str(i))]
            assert replayed == [], f"{len(replayed)} messages would be replayed into the feed"
            assert store.claim("telegram:-1005", "30") is True, "and new ones still get through"
            tables = {r["name"] for r in store.conn().execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            assert "seen_v1" not in tables, "the half-migrated leftovers are cleaned up"


def test_retention_is_the_core_s_job_not_one_source_s():
    """prune_seen used to run off the Telegram sweep loop, so a deployment
    reading anything else never pruned at all."""
    import inspect
    import tempfile

    assert hasattr(store, "prune_loop"), "the core owns its own retention schedule"
    assert "prune_seen" not in inspect.getsource(reader.TelegramSource._sweep_loop), \
        "the Telegram sweep must no longer prune tables it does not own"

    with tempfile.TemporaryDirectory() as tmp:
        path = f"{tmp}/retention.db"
        with other_database(path):
            assert store.claim("reddit:forhire", "old") is True
            order_id = store.insert_order("retention fixture", {"role": "x"}, ["l"])
            store.record_delivery(order_id, 1, 0, 5)
            store.conn().execute("UPDATE seen SET at = at - ?", (30 * 86400,))
            store.conn().execute("UPDATE orders SET created_at = created_at - ?", (30 * 86400,))
            store.conn().commit()

            store.prune_seen()
            assert store.claim("reddit:forhire", "old") is True, \
                "a claim older than the window is dropped, so the post could be seen again"
            assert store.recent_orders(10 ** 9) == [], "and the stale order goes with it"
            assert store.list_deliveries(order_id) == [], \
                "deliveries whose order is gone must not pile up"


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


def test_one_source_cannot_be_started_twice():
    """Two TelegramSources share one StringSession, and Telegram answers a
    second client on it with AUTH_KEY_DUPLICATED — the session is then dead."""
    try:
        registry.load(["telegram", "telegram"])
    except SystemExit as exc:
        assert "more than once" in str(exc)
    else:
        raise AssertionError("SOURCES=telegram telegram must not start two clients")


def test_add_answers_when_the_reader_is_not_connected():
    """The client is lazy and run() is supervised, so /add can land during a
    restart backoff. Telethon raises ConnectionError there, which is not an
    RPCError — it used to kill the handler and answer nothing."""
    idle = reader.TelegramSource()
    answer = asyncio.run(idle.add("@some_channel"))
    assert "не подключён" in answer, answer
    assert isinstance(answer, registry.Later), "a reconnect clears by itself: /add asks again"
    # /remove still works offline for a chat that is already on the list —
    # that is the case it exists for.
    tg_store.add_source(-1006666666666, "Отключённый чат", None, "live")
    assert asyncio.run(idle.drop("-1006666666666")) == "Удалён «Отключённый чат»."
    assert "не подключён" in asyncio.run(idle.drop("@never_seen"))

# --- forum mailbox -----------------------------------------------------------

# A Discourse notification as it actually arrives: the post in markdown, then
# the signature block that is identical on every letter.
N8N_BODY = """Hi everyone,

We run a self-hosted n8n on Hetzner behind Caddy and need someone to move the
queue over to Redis and push finished orders into Postgres over a webhook.

Long-term, paid hourly.

---

[Visit Topic](https://community.n8n.io/t/need-help/12345/1) or reply to this email to respond.

To unsubscribe from these emails, [click here](https://community.n8n.io/email/unsubscribe/abc).
"""


def letter(body: str = N8N_BODY, **over) -> bytes:
    """One forum letter. Keyword names are header names with dashes spelled as
    underscores; a None value removes that header entirely."""
    headers = {
        "Date": "Sat, 20 Sep 2026 09:12:00 +0000",
        "From": "n8n Community <noreply@community.n8n.io>",
        "To": "nightloom@example.com",
        "Subject": "[n8n Community] [Jobs] Need help moving the n8n queue to Redis",
        "Message-Id": "<topic/12345/67890@community.n8n.io>",
        "List-Id": "n8n Community | Jobs <jobs.community.n8n.io>",
        "List-Archive": "<https://community.n8n.io/t/need-help/12345>",
        "X-Discourse-Post-Id": "67890",
        "X-Discourse-Post-Number": "1",
        "X-Discourse-Topic-Id": "12345",
        "X-Discourse-Category": "Jobs",
        "X-Discourse-Sender": "acme_ops",
        "Content-Type": 'text/plain; charset="UTF-8"',
    }
    for key, value in over.items():
        name = "-".join(word.capitalize() for word in key.split("_"))
        if value is None:
            headers.pop(name, None)
        else:
            headers[name] = value
    raw = "\r\n".join(f"{k}: {v}" for k, v in headers.items()) + "\r\n\r\n" + body
    return raw.encode()


def test_mail_reads_a_new_job_topic():
    verdict, forum, [post] = mail.examine(letter())
    assert verdict == "ok" and forum is mail.FORUMS[0]
    assert post.source == "mail:n8n" and post.external_id == "12345"
    assert post.raw["title"] == "Need help moving the n8n queue to Redis", "tags are not the title"
    assert post.text.startswith("Need help moving the n8n queue to Redis\n\nHi everyone,"), \
        "the title goes to the models too: on a job board it is half the order"
    assert post.author == "acme_ops"
    assert post.url == "https://community.n8n.io/t/need-help/12345", "List-Archive, unwrapped"
    assert post.created_at == 1789895520, "the Date header, for stage 3's freshness"
    assert post.about == mail.FORUMS[0].about and post.context == (), \
        "stage 2 is told where it was posted, and nothing else"
    assert "Visit Topic" not in post.text and "unsubscribe" not in post.text, \
        "the signature is the same on every letter, and noise to a model"
    assert not post.text.rstrip().endswith("-"), "and so is the rule above it"


def test_mail_skips_everything_that_is_not_a_first_post():
    """A reply carries In-Reply-To; a digest or an admin mail carries no post id
    at all, which is a different thing and says so."""
    assert mail.examine(letter(in_reply_to="<topic/12345/67000@community.n8n.io>"))[0] == "reply"
    assert mail.examine(letter(x_discourse_post_number="7"))[0] == "reply"
    assert mail.examine(letter(x_discourse_post_id=None))[0] == "not_a_post"


def test_mail_skips_contractors_advertising_themselves():
    for subject in (
        "[n8n Community] [Jobs] [For Hire] Senior n8n developer, 5 years",
        "[n8n Community] [Jobs] [Offer] n8n automation studio",
        "[n8n Community] [Jobs] Experienced integrator for hire",
        "[n8n Community] [Jobs] HIRE ME for your Make scenarios",
    ):
        assert mail.examine(letter(subject=subject))[0] == "self_promo", subject


def test_mail_self_promo_does_not_eat_real_orders():
    """The bare forms are bounded on both sides.

    Unbounded, "hire me" matched inside "hire mechanic", which dropped a paying
    client as a contractor and said so only in a counter. A hyphen still reads
    as a boundary, so "for hire-to-own" is caught as before — not worth a
    lookahead for a subject nobody has written.
    """
    for subject in (
        "[n8n Community] [Jobs] Want to hire mechanic shop automation built",
        "[n8n Community] [Jobs] Need to hire members of a team for Make work",
        "[Make Community] [Hire a Pro/Hire Help] Looking for hiring a Make expert",
    ):
        assert mail.examine(letter(subject=subject))[0] == "ok", subject


def test_mail_skips_our_own_posts():
    assert mail.examine(letter(x_discourse_sender="nightloom"))[0] == "ours"
    assert mail.examine(letter(x_discourse_sender="NightLoom"))[0] == "ours", "case is not identity"


def test_mail_needs_one_of_the_watched_sections():
    _, forum, _ = mail.examine(letter(
        list_id="n8n Community | Built with n8n <built-with-n8n.community.n8n.io>",
        x_discourse_category="Built with n8n",
    ))
    assert forum is None, "the rest of the inbox is none of our business"

    # The category says the same thing, for the day List-ID is built differently.
    verdict, forum, _ = mail.examine(letter(list_id=None))
    assert (verdict, forum) == ("ok", mail.FORUMS[0])

    # But only beside its own forum's host: a "Questions" section on the Make
    # board is not the n8n one, and would be read as the wrong board's topic.
    _, forum, _ = mail.examine(letter(
        list_id="Make Community | Questions <questions.community.make.com>",
        x_discourse_category="Questions",
        message_id="<discourse/post/4242@community.make.com>",
        list_archive="<https://community.make.com/t/a-question/4242>",
    ))
    assert forum is None, "a category name alone does not say which forum"


def test_mail_reads_the_make_board_too():
    verdict, forum, [item] = mail.examine(letter(
        subject="[Make Community] [Hire a Pro/Hire Help] Stripe webhook into a Make scenario",
        list_id="Make Community | Hire Help <hire-help.hire-a-pro.community.make.com>",
        list_archive="<https://community.make.com/t/stripe-webhook/777>",
        x_discourse_category="Hire a Pro/Hire Help",
        x_discourse_topic_id="777",
        body="We need a scenario that verifies the Stripe signature before writing to Airtable.",
    ))
    assert verdict == "ok" and forum is mail.FORUMS[1]
    assert item.raw["title"] == "Stripe webhook into a Make scenario"
    assert item.url == "https://community.make.com/t/stripe-webhook/777"
    assert item.source == "mail:make" and "Make Community" in item.about


def question(body: str, board: str = "Questions", topic: str = "319102", **over) -> bytes:
    """A letter from one of the n8n question boards, as they really arrive."""
    host = {"Questions": "questions", "Help me Build my Workflow": "help-me-build-my-workflow"}[board]
    return letter(body, **{
        "subject": "n8n Community: Best way to process presentation PDFs in n8n?",
        "list_id": f"n8n Community | {board} <{host}.community.n8n.io>",
        "list_archive": f"<https://community.n8n.io/t/best-way/{topic}>",
        "message_id": "<discourse/post/595630@community.n8n.io>",
        "x_discourse_category": board,
        "x_discourse_topic_id": topic,
        "x_discourse_post_number": None,
        **over,
    })


def test_mail_reads_the_question_boards_only_when_they_pay():
    """Questions and Help me Build my Workflow are people after free advice.
    Only a topic that talks money is worth a model's time; the rest is counted
    and journalled, so a paying one the word list missed can be found."""
    free = "I want n8n to extract text from PDFs and summarise it. What would be the better workflow?"
    for board in ("Questions", "Help me Build my Workflow"):
        verdict, forum, posts = mail.examine(question(free, board))
        assert (verdict, posts) == ("unpaid", []), board
        assert forum is not None and forum.paid_only and forum.source != "mail:n8n", board

    verdict, forum, [post] = mail.examine(question(
        free + " Happy to pay someone to build it, budget around $200.",
        "Help me Build my Workflow",
    ))
    assert verdict == "ok" and forum.source == "mail:n8n-build"
    assert post.source == "mail:n8n-build" and post.external_id == "319102"
    assert post.raw["title"] == "Best way to process presentation PDFs in n8n?"
    assert post.about == forum.about and "free advice" in post.about, \
        "stage 2 is told what the board is, so a question is not taken for an order"
    verdict, forum, _ = mail.examine(question("Looking to hire a freelancer for this.", subject=None))
    assert (verdict, forum.source) == ("ok", "mail:n8n-questions"), "the subject is not needed"

    # The Jobs board is a hiring board: no money word is asked of it.
    assert mail.examine(letter(body="We need a Redis queue for n8n."))[0] == "ok"


def test_mail_paid_words_are_offers_to_pay_not_talk_of_payments():
    paid = (
        "Willing to pay for a working version.", "We can pay hourly.", "Budget: 300",
        "Paid gig, two weeks.", "I'd like to hire someone.", "Is anyone freelancing on this?",
        "$150 for the fix", "50 USD per workflow", "Bounty: EUR 100", "Compensation offered.",
        "$1,500 fixed", "€1.200 for both", "$5k budget-wise", "100$ for it", "1.500 € total",
        "I'll pay for your time.", "We’d pay for a solution", "Open to paying for help",
        "Paying for a working solution.", "This is a paid request.",
    )
    free = (
        "I'm on a paid plan and the webhook times out.", "A Stripe payment workflow fails.",
        "Hitting the rate limit on the HubSpot node.", "Use {{ $json.total }} in the field.",
        "Replace with $1 in the regex.", "Has anyone ever paid for a tool to catch this?",
        "Support on billing is unresponsive, I was charged twice.",
        "The API allows 500 calls per hour, how do I throttle?", "My workflow runs hourly.",
        "Set {{ 5 $json.count }} as the limit.",
    )
    for text in paid:
        assert mail.PAID.search(text), text
    for text in free:
        assert not mail.PAID.search(text), text

    # A forum post is untrusted input: a long run of numbers must not stall
    # the loop. Unbounded, this took seconds, growing with the square.
    started = time.perf_counter()
    assert not mail.PAID.search(",".join("7" for _ in range(20000)))
    assert time.perf_counter() - started < 0.5, "PAID backtracks over digit runs"

    # Searched with its whitespace folded: a hard-wrapped line or an &nbsp;
    # from the HTML part is still one space.
    for body in ("I am willing to\npay for this", "I am willing to\xa0pay for this"):
        assert mail.examine(question(body))[0] == "ok", repr(body)


def test_mail_unpaid_question_is_journalled_and_counted():
    source = "mail:n8n-questions"
    today = store.day()
    before = store.stats_between(today, today).get(source, {})
    sent = []
    verdict = asyncio.run(mail._handle(question("How do I loop over items?", topic="319901"), 0,
                                       collecting(sent)))
    assert (verdict, sent) == ("unpaid", [])
    after = store.stats_between(today, today)[source]
    assert after.get("rej:unpaid", 0) - before.get("rej:unpaid", 0) == 1
    assert after.get("letters", 0) - before.get("letters", 0) == 1, "a feed of its own in /stats"
    row = journalled(source, "319901")
    assert (row["outcome"], row["reason"]) == ("skipped", "unpaid")
    assert "loop over items" in row["post"]["text"]
    assert source in mail.MailSource().titles(), "and a name in the recap"


def test_mail_author_is_one_account_across_a_forums_sections():
    """One sign-up posts in Jobs and in the question boards alike, so «Блок»
    on one of their cards has to hold in the others."""
    _, _, [job] = mail.examine(letter(x_discourse_sender="Spammer"))
    _, _, [asked] = mail.examine(question("Willing to pay $50.", x_discourse_sender="spammer"))
    assert job.author_key == asked.author_key == "mail:n8n/spammer"
    _, _, [make] = mail.examine(letter(
        x_discourse_sender="spammer",
        list_id="Make Community | Hire Help <hire-help.hire-a-pro.community.make.com>",
    ))
    assert make.author_key == "mail:make/spammer", "the other forum is another account"


def test_mail_lifts_the_title_out_of_the_subjects_the_boards_really_send():
    """Both boards mail "n8n Community: <title>" and "📣 <title> — Make
    Community", not the bracketed form. Unread, the board's name rode along
    in front of every card's title."""
    _, _, [item] = mail.examine(letter(subject="n8n Community: Need a HubSpot sync built"))
    assert item.raw["title"] == "Need a HubSpot sync built"
    _, _, [item] = mail.examine(letter(
        subject="📣 Make.com Developer Needed – Karbon & RingCentral Integration — Make Community",
        list_id="Make Community | Hire a Pro Hire Help <hire-help.hire-a-pro.community.make.com>",
        x_discourse_category="Hire a Pro/Hire Help",
    ))
    assert item.raw["title"] == "Make.com Developer Needed – Karbon & RingCentral Integration", \
        "a dash inside the title stays, the board's name after the last one goes"
    # Neither shape: the subject is not the Make board's, the tags come off and
    # it is logged, rather than read as a title with the board's name in it.
    assert mail.title_of("[Make Community] Quick fix", mail.FORUMS[1]) == "Quick fix"


def test_mail_subject_shape_is_not_a_gate():
    """The headers have already said what the letter is. A forum that changes
    its subject format must not quietly cost us orders."""
    verdict, _, [item] = mail.examine(letter(subject="[n8n Community] Quick fix on a workflow"))
    assert verdict == "ok"
    assert item.raw["title"] == "Quick fix on a workflow", "leading tags are still stripped"


def test_mail_falls_back_to_a_link_it_can_build():
    _, _, [item] = mail.examine(letter(list_archive=None))
    assert item.url == "https://community.n8n.io/t/12345", "/t/<id> is what Discourse redirects"
    # No List-Archive and a Message-Id where the topic id should be: the board,
    # never an empty link on the card.
    _, _, [item] = mail.examine(letter(list_archive=None, x_discourse_topic_id=None))
    assert item.external_id == "<topic/12345/67890@community.n8n.io>"
    assert item.url == "https://community.n8n.io"


def test_mail_hands_the_models_the_whole_post():
    """Job posts put the stack in a requirements block at the bottom. The card
    used to show 800 characters of it, and a word list read the rest; now the
    models read it, so the adapter cuts nothing but the forum's own signature."""
    tail = "Stack: Postgres and Redis, self-hosted."
    long_post = ("We are a small agency looking for a long-term partner. " * 40 + tail
                 + "\n---\n[Visit Topic](https://x) or reply to this email.\n")
    _, _, [post] = mail.examine(letter(body=long_post))
    assert post.text.endswith(tail), "the bottom of the post survives, the signature does not"
    assert len(post.text) > 2000, "no excerpt: the stages cut to their own windows"


def test_mail_topic_is_alerted_on_once():
    assert mail_store.claim_topic("t-12345") is True
    assert mail_store.claim_topic("t-12345") is False, "one topic is one alert, forever"
    assert mail_store.claim_topic("t-12346") is True


def test_mail_state_survives_a_rewrite():
    mail_store.set_state("probe", "42")
    mail_store.set_state("probe", "43")
    assert mail_store.state("probe") == "43"
    assert mail_store.state("never-written") is None


def collecting(into: list):
    """A sink that keeps what it is handed, for the IMAP half of the mailbox:
    what the pipeline does with a post is the pipeline's tests' business."""
    async def sink(post):
        into.append(post)
        return True
    return sink


def test_mail_queues_each_topic_once_and_counts_every_letter():
    """A new topic goes into the one queue every feed shares, and meets the same
    two stages there. The headers stop the rest before a model is billed."""
    source = mail.FORUMS[0].source
    today = store.day()
    before = store.stats_between(today, today).get(source, {})

    async def go():
        drain()  # whatever an earlier check left queued is not this one's
        for raw in (
            letter(x_discourse_topic_id="55501"),
            # The same topic again: a redelivered letter, or a restart mid-cycle.
            letter(x_discourse_topic_id="55501"),
            letter(x_discourse_topic_id="55502",
                   subject="[n8n Community] [Jobs] [For Hire] n8n consultant"),
            b"Subject: password reset\r\n\r\nhello",
        ):
            await mail._handle(raw, 0, pipeline.sink)
        return drain()

    queued = asyncio.run(go())
    after = store.stats_between(today, today)[source]
    delta = {kind: n - before.get(kind, 0) for kind, n in after.items()}
    assert [(p.source, p.external_id) for p in queued] == [(source, "55501")], \
        "a topic already queued is not queued twice, and a [For Hire] never is"
    assert delta["letters"] == 3, "a letter that belongs to no watched list is not counted at all"
    assert delta["seen"] == 1, "what reached the models, counted by the sink like any feed's"
    assert delta["dupes"] == 1 and delta["rej:self_promo"] == 1
    assert delta.get("orders", 0) == 0 and delta.get("dropped", 0) == 0, \
        "whether it is an order is the models' to say, and to count"


def test_both_gates_count_workflow_automation_as_development():
    """The mailed boards are n8n and Make work. A gate that does not name it
    reads the whole board as not_dev, and not_dev is dropped without a card."""
    for prompt in (llm.CLASSIFY_PROMPT, llm.PARSE_PROMPT):
        assert "n8n" in prompt and "Make" in prompt and "automation" in prompt


def test_mail_topic_already_in_the_queue_is_not_queued_again():
    """The sink's claim and the ledger's are two commits. A read that failed
    between them gave the ledger's back; the next read of the letter must find
    the post already queued, not queue a second copy of it."""
    raw = letter(x_discourse_topic_id="55601")
    _, _, [post] = mail.examine(raw)

    async def go():
        drain()
        assert await pipeline.sink(post), "the first read got as far as the queue"
        return await mail._handle(raw, 0, pipeline.sink), drain()

    verdict, queued = asyncio.run(go())
    assert verdict == "dupe" and len(queued) == 1, "one post in the queue, not two"
    assert not mail_store.claim_topic(mail.topic_key(post)), "and the ledger has it now"


def test_mail_topics_meet_the_same_gate_as_a_chat_message():
    """Mail used to go to the chat on a word list, and the chat filled up with
    every topic the boards had. Now stage 2 reads a topic with the board as its
    context, and what it rejects stays out of the feed."""
    read, cards = [], []

    async def fake_parse(context, candidate, about=""):
        read.append((about, candidate))
        if "[offer]" in candidate.lower() or "my services" in candidate:
            return dict(OTHER, tier="b", reject="self_promo", is_order=True)
        return dict(ORDER, role="n8n-разработчик", stack=["n8n", "Redis"], tier="a",
                    reject=None, is_order=True, client=None,
                    description="Перенести очередь self-hosted n8n на Redis и писать заказы в Postgres.")

    async def nothing(*args, **kwargs):
        return None

    async def fake_deliver(order_id, payload, links):
        cards.append((payload, links))

    _, _, [order] = mail.examine(letter(x_discourse_topic_id="55701"))
    _, _, [promo] = mail.examine(letter(
        x_discourse_topic_id="55702", subject="[n8n Community] [Jobs] Automation agency",
        body="Check out my services: 200 workflows shipped, DM me.\n",
    ))
    saved = llm.parse, llm.draft_reply, llm.score_order, notify.deliver
    llm.parse, llm.draft_reply, llm.score_order, notify.deliver = (
        fake_parse, nothing, nothing, fake_deliver
    )
    try:
        asyncio.run(pipeline._handle(order))
        asyncio.run(pipeline._handle(promo))
    finally:
        llm.parse, llm.draft_reply, llm.score_order, notify.deliver = saved

    assert read[0][0] == mail.FORUMS[0].about, "stage 2 is told which board it reads"
    assert read[0][1].startswith("Need help moving the n8n queue to Redis"), \
        "and gets the title with the post"
    assert len(cards) == 1, "the contractor's advert never reaches the chat"
    payload, links = cards[0]
    assert payload["client"] == "acme_ops", "the forum handle, when stage 2 names nobody"
    assert links == ["https://community.n8n.io/t/need-help/12345"], "the card opens the topic"


def test_mail_first_run_does_not_replay_the_inbox():
    """A fresh install starts at the newest letter. Replaying an inbox would be
    a hundred alerts for topics that closed months ago."""
    sent, calls = [], []

    def fake_fetch(known_validity, last_uid):
        calls.append((known_validity, last_uid))
        if last_uid < 0:
            return 99, 4321, []
        return 99, last_uid, [(4322, letter(x_discourse_topic_id="9001"))]

    store._db.execute("DELETE FROM mail_state")
    store._db.commit()
    saved = mail._fetch_new
    mail._fetch_new = fake_fetch
    try:
        asyncio.run(mail._cycle(collecting(sent)))
        assert sent == [], "the first cycle only writes down where the mailbox is"
        assert mail_store.state("last_uid") == "4321"
        asyncio.run(mail._cycle(collecting(sent)))
    finally:
        mail._fetch_new = saved

    assert len(sent) == 1 and sent[0].external_id == "9001"
    assert mail_store.state("last_uid") == "4322", "the cursor moves per letter, not per cycle"
    assert calls == [(0, -1), (99, 4321)], "the second cycle resumes where the first stopped"


class FakeIMAP:
    """Just enough of imaplib to exercise the IMAP half offline, including the
    two quirks the adapter has to get right: `response()` answers with the code
    as its status, and `UID SEARCH n:*` is a range, not a lower bound."""

    def __init__(self, letters: dict, fails: set = frozenset(), gone: set = frozenset(),
                 validity: bytes = b"1234567"):
        self.letters = letters
        self.fails, self.gone = fails, gone
        self.fetched, self.selected, self.logged_in = [], None, None
        self.untagged = {"UIDVALIDITY": [validity]}

    def login(self, user, password):
        self.logged_in = (user, password)
        return "OK", [b"LOGIN completed"]

    def select(self, mailbox, readonly=False):
        self.selected = (mailbox, readonly)
        return "OK", [str(len(self.letters)).encode()]

    def response(self, code):
        # Not "OK": imaplib hands back the code itself as the status.
        return code, self.untagged.pop(code, [None])

    def logout(self):
        return "BYE", [b""]

    def noop(self):
        return "OK", [b""]

    def uid(self, command, *args):
        args = [a for a in args if a is not None]
        uids = sorted(self.letters)
        if command == "SEARCH":
            spec = " ".join(args).removeprefix("UID ").strip()
            if spec == "*:*":
                hits = uids[-1:]
            else:
                low = int(spec.split(":")[0])
                # The quirk this exists for: a range starting past the newest uid
                # is not empty, the server answers with that newest message.
                hits = [u for u in uids if u >= low] or uids[-1:]
            return "OK", [" ".join(str(u) for u in hits).encode()]
        if command == "FETCH":
            uid = int(args[0])
            self.fetched.append((uid, args[1]))
            if uid in self.fails:
                return "NO", [None]
            if uid in self.gone:
                # Deleted between the search and the fetch: OK, and nothing in it.
                return "OK", [None]
            return "OK", [(f"1 (UID {uid} BODY[] ".encode(), self.letters[uid]), b")"]
        raise AssertionError(command)


def test_mail_search_survives_the_uid_range_quirk():
    conn = FakeIMAP({10: letter(x_discourse_topic_id="810"), 11: letter(x_discourse_topic_id="811")})
    saved = mail._conn
    mail._conn = conn
    try:
        _, _, nothing = mail._fetch_new(mail._validity, 11)
        assert nothing == [], "'12:*' answers with the newest letter; it is not a new one"
        _, _, fresh = mail._fetch_new(mail._validity, 10)
        assert [uid for uid, _ in fresh] == [11]
        _, baseline, _ = mail._fetch_new(mail._validity, -1)
        assert baseline == 11, "with no cursor, start at the newest letter"
    finally:
        mail._conn = saved
    assert conn.fetched and all("PEEK" in spec for _, spec in conn.fetched), \
        "a plain BODY[] fetch would mark the letter read on the server"


def test_mail_connect_is_read_only_and_reads_the_uidvalidity():
    """EXAMINE, and a UIDVALIDITY that is actually parsed: imaplib's response()
    returns the code as its status, so checking it for "OK" silently left the
    adapter unable to notice a rebuilt mailbox."""
    conn = FakeIMAP({})
    saved_cls, saved_conn, saved_validity = mail.imaplib.IMAP4_SSL, mail._conn, mail._validity
    mail.imaplib.IMAP4_SSL = lambda host, port, timeout=None: conn
    mail._conn = None
    try:
        assert mail._connect() is conn
        assert conn.selected == (mail.FOLDER, True), "read-only, so nothing can be flagged"
        assert conn.logged_in == (mail.USER, mail.PASSWORD)
        assert mail._validity == 1234567, "a validity of 0 would never re-baseline"
    finally:
        mail.imaplib.IMAP4_SSL, mail._conn, mail._validity = saved_cls, saved_conn, saved_validity


def test_mail_topic_ids_do_not_collide_between_the_two_boards():
    """Topic ids are per forum and both boards are in the same low range, so a
    bare id as the ledger key would let one board silence the other."""
    _, _, [n8n] = mail.examine(letter(x_discourse_topic_id="4120"))
    _, _, [make] = mail.examine(letter(
        subject="[Make Community] [Hire a Pro/Hire Help] Airtable sync",
        list_id="Make Community | Hire Help <hire-help.hire-a-pro.community.make.com>",
        x_discourse_category="Hire a Pro/Hire Help",
        x_discourse_topic_id="4120",
    ))
    assert mail.topic_key(n8n) != mail.topic_key(make) and n8n.external_id == make.external_id == "4120"
    assert mail_store.claim_topic(mail.topic_key(n8n)), "first board, first alert"
    assert mail_store.claim_topic(mail.topic_key(make)), \
        "the other board's topic 4120 is a different topic"


def test_mail_cursor_never_passes_a_letter_it_could_not_read():
    conn = FakeIMAP({20: letter(), 21: letter()}, fails={21})
    saved = mail._conn
    mail._conn = conn
    try:
        try:
            mail._fetch_new(mail._validity, 19)
        except mail.imaplib.IMAP4.error:
            pass
        else:
            raise AssertionError("a letter that answered NO must stop the cycle, not be skipped")

        # A letter deleted from the phone between the search and the fetch is a
        # different thing: it is gone, and waiting for it would wedge the loop.
        conn = FakeIMAP({22: letter(), 23: letter()}, gone={22})
        mail._conn = conn
        _, _, letters = mail._fetch_new(mail._validity, 21)
        assert [uid for uid, _ in letters] == [23]
    finally:
        mail._conn = saved


def test_mail_gives_the_claim_back_when_the_queue_fails():
    """A database that will not take the post raises past the sink. The topic
    must not stay claimed, or the retry would count it as a duplicate and lose
    the order."""
    async def boom(post):
        raise sqlite3.OperationalError("database is locked")

    raw = letter(x_discourse_topic_id="7700")
    try:
        asyncio.run(mail._handle(raw, 0, boom))
    except sqlite3.OperationalError:
        pass
    else:
        raise AssertionError("the failure has to reach the cycle, which keeps the cursor back")

    _, _, [post] = mail.examine(raw)
    assert mail_store.claim_topic(mail.topic_key(post)), "the topic is free again for the next read"


def test_mail_first_letter_into_an_empty_inbox_is_delivered():
    """A fresh mailbox baselines at uid 0, and a missing cursor is not uid 0:
    reading them as the same swallows the first letter that ever arrives."""
    sent = []
    store._db.execute("DELETE FROM mail_state")
    mail_store.set_state("uidvalidity", str(mail._validity))
    store._db.commit()
    saved_conn = mail._conn
    try:
        mail._conn = FakeIMAP({})
        asyncio.run(mail._cycle(collecting(sent)))
        assert sent == [] and mail_store.state("last_uid") == "0", \
            "an empty inbox still writes down where it starts"
        mail._conn = FakeIMAP({7: letter(x_discourse_topic_id="7007")})
        asyncio.run(mail._cycle(collecting(sent)))
    finally:
        mail._conn = saved_conn

    assert [p.external_id for p in sent] == ["7007"], "the first letter is read, not a baseline"
    assert mail_store.state("last_uid") == "7"


def test_mail_without_a_sender_is_not_mistaken_for_our_own_post():
    """With MAIL_SELF left blank, comparing two empty strings would call every
    letter our own and drop the entire feed."""
    saved = mail.SELF
    mail.SELF = ""
    try:
        verdict, _, [item] = mail.examine(letter(x_discourse_sender=None))
        assert verdict == "ok" and item.author is None
    finally:
        mail.SELF = saved


def test_mail_reads_a_letter_shaped_the_way_discourse_sends_them():
    """The fixtures above are single-part ASCII. The real thing is
    multipart/alternative, quoted-printable, with an encoded subject."""
    from email.message import EmailMessage

    msg = EmailMessage()
    msg["From"] = "n8n Community <noreply@community.n8n.io>"
    msg["Subject"] = "[n8n Community] [Jobs] Café API sur un n8n self-hosted"
    msg["List-Id"] = "n8n Community | Jobs <jobs.community.n8n.io>"
    msg["List-Archive"] = "<https://community.n8n.io/t/cafe-api/4242>"
    msg["X-Discourse-Post-Id"] = "9001"
    msg["X-Discourse-Topic-Id"] = "4242"
    msg["X-Discourse-Category"] = "Jobs"
    msg["X-Discourse-Sender"] = "le_client"
    msg.set_content(
        "Nous avons besoin d'une API café déployée sur Docker.\n\n"
        "---\n\n[Visit Topic](https://community.n8n.io/t/cafe-api/4242/1)"
        " or reply to this email to respond.\n"
    )
    msg.add_alternative("<p>Nous avons besoin d'une API caf\u00e9.</p>", subtype="html")
    raw = msg.as_bytes()
    assert b"=?utf-8?" in raw.lower(), "the subject really is RFC 2047 encoded"

    verdict, forum, [item] = mail.examine(raw)
    assert verdict == "ok" and forum is mail.FORUMS[0]
    assert item.raw["title"] == "Café API sur un n8n self-hosted", "encoded subjects decode"
    assert item.text == ("Café API sur un n8n self-hosted\n\n"
                         "Nous avons besoin d'une API café déployée sur Docker."), \
        "the plain part, decoded, without the signature"


def test_mail_falls_back_to_the_html_part():
    """Discourse sends both parts, but an HTML-only letter must not turn into a
    card with nothing to read."""
    from email.message import EmailMessage

    msg = EmailMessage()
    msg["Subject"] = "[n8n Community] [Jobs] Webhook work"
    msg["List-Id"] = "n8n Community | Jobs <jobs.community.n8n.io>"
    msg["X-Discourse-Post-Id"] = "3"
    msg["X-Discourse-Topic-Id"] = "4243"
    msg["X-Discourse-Sender"] = "client"
    msg.set_content("<p>We need a <b>webhook</b> &amp; a queue worker.</p>", subtype="html")

    _, _, [item] = mail.examine(msg.as_bytes())
    assert "webhook" in item.text and "<b>" not in item.text, "tags out, text kept"
    assert "&amp;" not in item.text and "&" in item.text, "entities are unescaped"


def test_mail_rebuilt_mailbox_starts_over_at_the_newest_letter():
    """UIDVALIDITY is the only signal that the uids restarted. _connect reads
    it and _fetch_new acts on it — this is the test that joins the two halves,
    which is what made the broken read of it invisible before."""
    sent = []
    store._db.execute("DELETE FROM mail_state")
    store._db.commit()
    saved = mail.imaplib.IMAP4_SSL, mail._conn, mail._validity
    mail._conn = None
    mail.imaplib.IMAP4_SSL = lambda host, port, timeout=None: FakeIMAP(
        {40: letter(x_discourse_topic_id="8001")}, validity=b"111"
    )
    try:
        asyncio.run(mail._cycle(collecting(sent)))
        assert (mail_store.state("uidvalidity"), mail_store.state("last_uid")) == ("111", "40")

        # The folder is rebuilt: same mailbox, new numbering from 1.
        mail._conn = None
        mail.imaplib.IMAP4_SSL = lambda host, port, timeout=None: FakeIMAP(
            {1: letter(x_discourse_topic_id="8002")}, validity=b"222"
        )
        asyncio.run(mail._cycle(collecting(sent)))
    finally:
        mail.imaplib.IMAP4_SSL, mail._conn, mail._validity = saved

    assert mail_store.state("uidvalidity") == "222"
    assert mail_store.state("last_uid") == "1", "the cursor follows the new numbering"
    assert sent == [], "a rebuild re-baselines; it does not replay the folder"


def test_mail_one_unreadable_letter_does_not_stop_the_feed_forever():
    """The cursor waits for a letter the server refuses — but not indefinitely,
    or one bad uid would hold up every order behind it."""
    sent = []
    store._db.execute("DELETE FROM mail_state")
    mail_store.set_state("uidvalidity", str(mail._validity))
    mail_store.set_state("last_uid", "49")
    conn = FakeIMAP(
        {50: letter(x_discourse_topic_id="8100"), 51: letter(x_discourse_topic_id="8101")},
        fails={50},
    )
    saved = mail._conn, dict(mail._retries)
    mail._conn = conn
    mail._retries.clear()
    try:
        for attempt in range(mail.RETRIES - 1):
            try:
                asyncio.run(mail._cycle(collecting(sent)))
            except mail.imaplib.IMAP4.error:
                pass
            else:
                raise AssertionError(f"attempt {attempt}: a refused fetch has to fail the cycle")
            assert mail_store.state("last_uid") == "49", "the cursor stays behind the letter"
            assert sent == [], "and nothing behind it is delivered out of order"
        asyncio.run(mail._cycle(collecting(sent)))  # the last attempt gives up on uid 50
    finally:
        mail._conn = saved[0]
        mail._retries.clear()
        mail._retries.update(saved[1])

    assert [p.external_id for p in sent] == ["8101"], "the letter behind it finally gets through"
    assert mail_store.state("last_uid") == "51"


# --- LinkedIn job alerts, by mail ---------------------------------------------

# What a digest's links carry and its footer says. None of it may reach a post,
# the journal or a log line.
LI_SECRETS = ("SECRETMID", "SECRETSIG", "SECRETAUTH", "trackingId", "Ivan Petrov", "Nightloom CTO")
LI_DIGEST = "email_job_alert_digest_01"
LI_CREATED = "email_job_alert_confirmation_01"
LI_JOBS = (
    ("4474359728", "Automation Engineer - Influencers", "ElevenLabs", "Spain", ()),
    ("4472881272", "Automation Engineer (Customer Service)", "Jobgether", "Netherlands",
     ("This company is actively hiring", "Apply with resume & profile")),
    ("4470000001", "Freelance AWS Engineer", "DiscoverIT Recruitment", "Germany", ()),
    ("4470000002", "n8n Developer | Part-time, remote", "Data Pal", "European Union",
     ("Apply with resume & profile",)),
)
LI_RULE = "\n---------------------------------------------------------\n\n\n"


def li_letter(jobs=LI_JOBS, template: str = LI_DIGEST, signed: bool = True, *,
              head: str | None = None, alert: str = "7712345", unsubscribe: bool = True,
              **over) -> bytes:
    """A LinkedIn job alert as it arrives forwarded: multipart/alternative, the
    receiving Gmail's Authentication-Results on top, tokens in every link and
    the owner's name in the footer. `jobs` is (job id, title, company, location,
    flags) per block; `over` sets or (with None) drops headers."""
    from email.message import EmailMessage

    created = template == LI_CREATED
    if head is None:
        head = ("Your job alert has been created:  n8n in European Union.\n"
                "You’ll receive notifications when new jobs are posted that match your"
                " preferences." if created else
                f"Your job alert for n8n in European Union\n{len(jobs) * 5} new jobs match"
                " your preferences.")
    track = (f"?alertAction=markasviewed&savedSearchId={alert}&savedSearchAuthToken=SECRETAUTH"
             if created else
             "?trackingId=abc%3D%3D&midToken=SECRETMID&midSig=SECRETSIG&trk=eml-{t}"
             "-primary_job_list-0-jobcard_body_text_0_jobid_{j}_ssid_{a}_fmid_x")
    blocks = []
    for job_id, title, company, location, flags in jobs:
        link = (f"https://www.linkedin.com/comm/jobs/view/{job_id}/"
                + track.format(t=template, j=job_id, a=alert))
        blocks.append("\n".join([title, company, location, *flags, f"View job: {link}"]))
    body = (f"{head}\n\n" + LI_RULE.join(blocks) + LI_RULE
            + "See all jobs on LinkedIn:  https://www.linkedin.com/comm/jobs/search-results/"
            "?keywords=n8n&f_TPR=a&f_SAL=f_SA_id_227001&geoId=91000000&midToken=SECRETMID\n\n"
            "This email was intended for Ivan Petrov (Nightloom CTO)\n"
            f"Unsubscribe: https://www.linkedin.com/job-alert-email-unsubscribe?savedSearchId={alert}"
            "&savedSearchAuthToken=SECRETAUTH\n")
    msg = EmailMessage()
    headers = {
        "From": "LinkedIn Job Alerts <jobalerts-noreply@linkedin.com>",
        "To": "ivan.petrov@gmail.com",
        "Subject": f"“n8n”: {jobs[0][2]} - {jobs[0][1]} posted on 10/1/26" if jobs else "“n8n”",
        "Date": "Thu, 01 Oct 2026 07:10:00 +0000",
        "Message-ID": f"<{alert}.{template}.{len(jobs)}@linkedin.com>",
        "X-LinkedIn-Class": "SAVEDSEARCH",
        "X-LinkedIn-Template": template,
        "Authentication-Results": (
            "mx.google.com; dkim=pass header.i=@linkedin.com header.s=d2048-201806 header.b=abc;"
            " arc=pass (i=1 spf=pass dkim=pass dkdomain=linkedin.com); spf=pass"
            if signed else
            "mx.google.com; dkim=pass header.i=@evil.example header.s=s1 header.b=abc; spf=fail"
        ),
    }
    if unsubscribe and not created:
        headers["List-Unsubscribe"] = (
            "<https://www.linkedin.com/job-alert-email-unsubscribe?savedSearchId="
            f"{alert}&savedSearchAuthToken=SECRETAUTH>")
    for key, value in over.items():
        name = "-".join(word.capitalize() for word in key.split("_"))
        if value is None:
            headers.pop(name, None)
        else:
            headers[name] = value
    for name, value in headers.items():
        msg[name] = value
    msg.set_content(body)
    msg.add_alternative("<html><body>LinkedIn</body></html>", subtype="html")
    return msg.as_bytes()


@contextlib.contextmanager
def linkedin_on(on: bool = True):
    saved = mail.LINKEDIN
    mail.LINKEDIN = on
    try:
        yield
    finally:
        mail.LINKEDIN = saved


def li_examine(raw: bytes):
    with linkedin_on():
        return mail.examine(raw)


def test_linkedin_digest_becomes_a_post_per_role():
    verdict, alert, posts = li_examine(li_letter())
    assert verdict == "ok" and alert.source == "mail:li:7712345"
    assert alert.title == "LinkedIn · n8n · European Union"
    assert (alert.new, alert.shown) == ("20", 4)
    assert [p.external_id for p in posts] == ["4474359728", "4472881272", "4470000001", "4470000002"]
    first = posts[0]
    assert first.source == "mail:li:7712345"
    assert first.text == "Automation Engineer - Influencers\nElevenLabs\nSpain"
    assert first.url == "https://www.linkedin.com/jobs/view/4474359728/", "rebuilt, not the letter's"
    assert first.author == "ElevenLabs" and first.author_key == "mail:li/elevenlabs"
    assert first.created_at == 1790838600, "the letter's Date"
    assert "“n8n” in European Union" in first.about and "not read" in first.about
    assert first.raw == {"title": "Automation Engineer - Influencers",
                         "job_ids": ["4474359728"], "alert": "7712345"}
    assert posts[1].text == "Automation Engineer (Customer Service)\nJobgether\nNetherlands", \
        "the flags under a job are LinkedIn's, not the job's"
    for post in posts:
        dumped = json.dumps(dataclasses_asdict(post), ensure_ascii=False)
        for secret in (*LI_SECRETS, "See all jobs", "Unsubscribe", "View job"):
            assert secret not in dumped, (secret, post.external_id)


def test_linkedin_post_tells_stage_2_it_is_title_only():
    """Stage 2 judges a listing of only a title by that title, never as
    no_task, and tells one from its POSTED IN line. Reworded on one side
    alone, the rule matches nothing and such roles go back to being dropped."""
    _, _, posts = li_examine(li_letter())
    assert posts and all("job alert" in p.about for p in posts)
    assert "POSTED IN says it came from a job alert" in llm.PARSE_PROMPT
    assert all(p.title_only for p in posts), "and the pipeline that there is nothing else"
    assert not post("telegram:-1", "1", "нужен бот", "l").title_only, "which no other post is"


def test_linkedin_staff_vacancy_with_only_a_title_makes_no_card():
    """A digest's six staff vacancies became six cards that said who hires and
    for what role, and nothing of the work: the letter has no description, and
    linkedin.com is not read. Such a vacancy is rejected as `title_only`,
    counted and journalled, and leaves the queue. A contract title still makes
    a card, which says where the task is instead of what stage 2 guessed, and
    whose score and draft read the listing rather than the guess. Two
    employers' contracts for one role stay two cards. A vacancy from anywhere
    else keeps its feed."""
    jobs = (
        ("4610000001", "Automation Engineer", "Acme Robotics", "London, United Kingdom", ()),
        ("4610000002", "n8n Developer", "Globex", "United Kingdom",
         ("This company is actively hiring",)),
        ("4610000003", "Contract n8n Developer – 6 months", "Initech", "United Kingdom", ()),
        ("4610000004", "Contract n8n Developer – 6 months", "Umbrella", "United Kingdom", ()),
    )
    verdict, alert, listings = li_examine(li_letter(jobs, alert="6100001"))
    assert verdict == "ok" and len(listings) == 4
    source, elsewhere = alert.source, "telegram:-1006100"
    staff = post(elsewhere, "go", "нужен Go-разработчик в штат, офис в Берлине",
                 "https://t.me/c/61/1")
    guessed = "Настроить сценарии n8n для CRM и сдать их с документацией."
    # Words no other check's orders share: these stay in the database.
    staff_words = "Компания ищет разработчика в штат: " + gibberish(612)

    async def create(**kw):
        system, user = kw["messages"][0]["content"], kw["messages"][1]["content"]
        if system == llm.CLASSIFY_PROMPT:
            return stage_1_answers_all(kw)
        text = user.split("CANDIDATE:\n", 1)[1]
        if text.startswith("Contract"):
            return answered(json.dumps({
                "is_order": True, "reject": None, "dev_evidence": "Contract n8n Developer",
                "title": "n8n-разработчик на контракт", "stack": ["n8n"],
                "description": guessed, "red_flags": []}))
        return answered(json.dumps({
            "is_order": True, "reject": "vacancy", "dev_evidence": None,
            "title": "Разработчик в штат " + gibberish(613, 3), "stack": [], "red_flags": [],
            "description": staff_words}))

    vacancy = {"is_order": True, "reject": "vacancy", "tier": "v"}
    assert pipeline.stage_2_outcome(vacancy, title_only=True) == ("rejected", pipeline.TITLE_ONLY)
    assert pipeline.stage_2_outcome(vacancy) == ("order", "vacancy")
    assert pipeline.stage_2_outcome({"reject": None, "tier": "a"}, True) == ("order", None)
    assert pipeline.stage_2_outcome(None, True) == ("not_order", None)

    sent: list[int] = []

    async def go():
        drain()
        for one in (*listings, staff):
            assert await pipeline.sink(one)
        worker = asyncio.create_task(pipeline.run())
        await _settle(lambda: not queued(source) and not queued(elsewhere))
        await _restart(worker)

    with provider(create), quick_pipeline(), wired(sent):
        asyncio.run(go())

    got = {p.external_id: journalled(source, p.external_id) for p in listings}
    vacancies, contract = (got["4610000001"], got["4610000002"]), got["4610000003"]
    rival = got["4610000004"]
    for row in vacancies:
        assert (row["outcome"], row["reason"]) == ("rejected", "title_only"), row
        assert row["stage2"]["answer"]["reject"] == "vacancy", "the model's answer as it gave it"
        assert row["order_id"] is None
    assert contract["outcome"] == "order" and contract["order_id"], contract
    assert rival["outcome"] == "order" and rival["order_id"] != contract["order_id"], \
        "the same answer about another company's listing is not a repost"
    other = journalled(elsewhere, "go")
    assert other["outcome"] == "order" and other["order_id"], other
    assert sorted(sent) == sorted(
        [contract["order_id"], rival["order_id"], other["order_id"]]), sent

    today = store.day()
    counted = store.stats_between(today, today)
    assert counted[source].get("rej:title_only") == 2 and "vacancies" not in counted[source], \
        counted[source]
    assert counted[source].get("orders") == 2 and "dupes" not in counted[source], counted[source]
    assert counted[elsewhere].get("vacancies") == 1 and "rej:title_only" not in counted[elsewhere]
    assert ("вакансия без описания: только должность и компания", 2) in bot._rejects(
        counted[source]), "and /stats says what they were"

    card = json.loads(store.get_order(contract["order_id"])["payload"])
    assert card["title_only"] is True and card["tier"] == "a", card
    assert card["description"] == listings[2].text, \
        "what the score and the draft read is the listing, not the guess"
    shown = bot.render(card, ["https://www.linkedin.com/jobs/view/4610000003/"])
    assert bot.TITLE_ONLY_NOTE in shown and guessed not in shown, shown
    assert "Initech\nUnited Kingdom</blockquote>" in shown, "the listing is quoted as it came"
    assert shown.startswith("<b>n8n-разработчик на контракт</b>"), shown
    kept = json.loads(store.get_order(other["order_id"])["payload"])
    assert "title_only" not in kept and kept["tier"] == "v", kept
    assert staff_words in bot.render(kept, ["https://t.me/c/61/1"]), \
        "a vacancy with words of its own keeps them on its card"

    # An answer that brings the flag itself does not hide anybody's description.
    data = {"is_order": True, "reject": None, "title": "Бот " + gibberish(614, 3),
            "description": "Сделать бота: " + gibberish(615), "stack": [], "title_only": True,
            "tier": "a"}
    sent.clear()
    with wired(sent):
        payload = dict(data)

        async def parse(context, candidate, about=""):
            return payload

        saved = llm.parse
        llm.parse = parse
        try:
            asyncio.run(pipeline._handle(post(elsewhere, "flag", "нужен бот " + gibberish(611),
                                              "https://t.me/c/61/2")))
        finally:
            llm.parse = saved
    assert sent and "title_only" not in payload, payload


def dataclasses_asdict(post: Post) -> dict:
    import dataclasses
    return dataclasses.asdict(post)


def test_linkedin_one_role_in_four_cities_is_one_post():
    jobs = [(f"44800000{i}", "Automation Engineer - Influencers", "ElevenLabs ", city, ())
            for i, city in enumerate(("Spain", "Germany", "Poland", "Spain"))]
    jobs.insert(2, ("4480000099", "Sales Lead", "ElevenLabs", "Spain", ()))
    jobs.append(("4480000098", "automation engineer -  influencers", "elevenlabs", "Italy", ()))
    _, alert, posts = li_examine(li_letter(jobs))
    assert alert.shown == 6 and len(posts) == 2, "case and spacing do not make another role"
    role = posts[0]
    assert role.text == "Automation Engineer - Influencers\nElevenLabs\nSpain\nGermany\nPoland\nItaly"
    assert role.raw["job_ids"] == ["448000000", "448000001", "448000002", "448000003", "4480000098"]
    assert role.external_id == "448000000"


def test_linkedin_confirmation_is_read_like_a_digest():
    verdict, alert, posts = li_examine(li_letter(template=LI_CREATED, alert="8800001"))
    assert verdict == "ok" and alert.source == "mail:li:8800001", \
        "no List-Unsubscribe: the id is in the links"
    assert (alert.query, alert.place, alert.new) == ("n8n", "European Union", "")
    assert len(posts) == 4 and all("SECRETAUTH" not in p.url for p in posts)


def test_linkedin_heads_it_knows():
    for head, query, place, new in (
        ("Your job alert for devops in European Union\n1 new job matches your preferences.",
         "devops", "European Union", "1"),
        ("Your job alert for automation engineer in United States\n30+ new jobs match.",
         "automation engineer", "United States", "30+"),
        ('Your job alert for Integration Engineer OR "API Integration" in Europe\n7 new jobs match.',
         'Integration Engineer OR "API Integration"', "Europe", "7"),
        ("Your job alert for jobs in tech in Berlin\n2 new jobs match your preferences.",
         "jobs in tech", "Berlin", "2"),
    ):
        verdict, alert, posts = li_examine(li_letter(head=head))
        assert verdict == "ok" and (alert.query, alert.place, alert.new) == (query, place, new), head
        assert posts[0].raw["title"] == "Automation Engineer - Influencers", \
            "the head is two lines, the job starts after them"


def test_linkedin_titles_are_read_by_the_line():
    odd = (
        ("4490000001", "Senior DevOps | AWS | Remote", "Order and Chaos - Carrière", "France", ()),
        ("4490000002", "🤖 Consultant \"IA", "NTT DATA", "Spain", ("This company is actively hiring",)),
        ("4490000003", "Backend / Integrations – contract", "Free-Work", "Belgium",
         ("Apply with resume & profile", "This company is actively hiring")),
    )
    _, _, posts = li_examine(li_letter(odd))
    assert [(p.raw["title"], p.author) for p in posts] == [
        ("Senior DevOps | AWS | Remote", "Order and Chaos - Carrière"),
        ("🤖 Consultant \"IA", "NTT DATA"),
        ("Backend / Integrations – contract", "Free-Work"),
    ]
    assert all("hiring" not in p.text and "Apply with" not in p.text for p in posts)


def test_linkedin_unsigned_letter_is_not_an_order():
    """From says LinkedIn, the signature does not: anyone can write the first."""
    forged = (
        li_letter(signed=False),
        # Gmail's own verdict is the top one; a pass further down came with the letter.
        li_letter(authentication_results="mx.google.com; dkim=fail header.i=@linkedin.com"),
        li_letter(authentication_results="mx.google.com; dkim=pass header.d=linkedin.com.evil.example"),
        li_letter(authentication_results="evil.example; dkim=pass header.i=@linkedin.com"),
        li_letter(authentication_results=None),
    )
    for raw in forged:
        verdict, alert, posts = li_examine(raw)
        assert (verdict, posts) == ("li_unsigned", []), raw[:400]
        assert alert.source == "mail:li", "an unsigned letter's alert id is not believed"
    raw = li_letter(authentication_results="mx.google.com; dkim=pass header.d=mail.linkedin.com")
    assert li_examine(raw)[0] == "ok", "LinkedIn signs from subdomains too"

    from email.message import EmailMessage
    msg = EmailMessage()
    msg["Authentication-Results"] = "mx.google.com; dkim=fail header.i=@linkedin.com"
    msg["Authentication-Results"] = "mx.google.com; dkim=pass header.i=@linkedin.com"
    assert not mail.linkedin.signed(msg), "only the topmost header is Gmail's"

    async def go():
        drain()
        verdict = await mail._handle(li_letter(signed=False, alert="9900001"), 0, pipeline.sink)
        return verdict, drain()

    with linkedin_on():
        verdict, queued = asyncio.run(go())
    assert (verdict, queued) == ("li_unsigned", []), "nothing of it reaches the queue"
    row = journalled("mail:li", "<9900001.email_job_alert_digest_01.4@linkedin.com>")
    assert (row["outcome"], row["reason"]) == ("skipped", "li_unsigned")
    assert "ElevenLabs" in row["post"]["text"], "the jobs it carried, to find it by"
    assert not any(secret in json.dumps(row, ensure_ascii=False) for secret in LI_SECRETS)


def test_linkedin_letters_it_cannot_read_are_journalled():
    async def go(raw):
        with linkedin_on():
            return await mail._handle(raw, 0, collecting([]))

    today = store.day()
    before = store.stats_between(today, today).get("mail:li:9900002", {})
    paused = li_letter((), template="email_job_alert_paused_01", alert="9900002")
    assert asyncio.run(go(paused)) == "li_template"
    row = journalled("mail:li:9900002", "<9900002.email_job_alert_paused_01.0@linkedin.com>")
    assert (row["reason"], row["note"]) == ("li_template", "email_job_alert_paused_01")

    empty = li_letter((), alert="9900002")
    assert asyncio.run(go(empty)) == "li_empty", "a known template with no jobs: the format moved"
    assert journalled("mail:li:9900002", "<9900002.email_job_alert_digest_01.0@linkedin.com>")
    after = store.stats_between(today, today)["mail:li:9900002"]
    assert after["rej:li_template"] - before.get("rej:li_template", 0) == 1
    assert after["rej:li_empty"] - before.get("rej:li_empty", 0) == 1
    assert after["letters"] - before.get("letters", 0) == 2


def test_linkedin_reads_what_it_can_rather_than_lose_it():
    """A renamed template, or a letter that names no alert, still carries jobs:
    those are orders, and the template and the id are only bookkeeping."""
    verdict, alert, posts = li_examine(li_letter(template="email_job_alert_digest_02"))
    assert verdict == "ok" and len(posts) == 4
    raw = li_letter(unsubscribe=False, alert="")
    verdict, alert, posts = li_examine(raw.replace(b"ssid__fmid", b"_fmid"))
    assert verdict == "ok" and alert.source == "mail:li" and len(posts) == 4


def test_linkedin_role_in_two_alerts_is_read_once_until_it_expires():
    role = (("4500000001", "Make.com Automation Consultant", "TwoAlerts GmbH", "Austria", ()),)
    again = (("4500000002", "Make.com automation consultant", "TwoAlerts GmbH", "Vienna", ()),)
    today = store.day()
    before = store.stats_between(today, today).get("mail:li:5500002", {})

    async def go(raw):
        drain()
        with linkedin_on():
            verdict = await mail._handle(raw, 0, pipeline.sink)
        return verdict, drain()

    assert asyncio.run(go(li_letter(role, alert="5500001")))[0] == "queued"
    verdict, queued = asyncio.run(go(li_letter(again, alert="5500002")))
    assert (verdict, queued) == ("dupe", []), "the same role from another alert"
    after = store.stats_between(today, today)["mail:li:5500002"]
    assert after["dupes"] - before.get("dupes", 0) == 1
    assert after["jobs"] - before.get("jobs", 0) == 1
    row = journalled("mail:li:5500002", "4500000002")
    assert (row["reason"], row["note"]) == (
        "li_repeat", "mail:linkedin:twoalerts gmbh|make.com automation consultant"), \
        "a role is a guess about two jobs being one, and the journal can show it wrong"

    key = "mail:linkedin:twoalerts gmbh|make.com automation consultant"
    store._db.execute("UPDATE mail_seen SET at = at - ? WHERE topic_id = ?",
                      (mail.LI_ROLE_TTL + 1, key))
    store._db.commit()
    verdict, queued = asyncio.run(go(li_letter(again, alert="5500002")))
    assert verdict == "queued" and [p.external_id for p in queued] == ["4500000002"], \
        "a role opened again after the TTL is a new order"


def test_linkedin_sink_failing_mid_letter_keeps_the_cursor_and_the_roles():
    jobs = tuple((f"46000000{i}", f"Integration Engineer {i}", "MidLetter Ltd", "Remote", ())
                 for i in range(3))
    raw = li_letter(jobs, alert="5600001")
    taken, calls = [], []

    async def flaky(post):
        calls.append(post.external_id)
        if len(calls) == 2:
            raise sqlite3.OperationalError("database is locked")
        taken.append(post.external_id)
        return True

    def fetch(known_validity, last_uid):
        return known_validity, last_uid, [(last_uid + 1, raw)]

    store._db.execute("DELETE FROM mail_state")
    mail_store.set_state("uidvalidity", "99")
    mail_store.set_state("last_uid", "300")
    saved = mail._fetch_new
    mail._fetch_new = fetch
    try:
        with linkedin_on():
            try:
                asyncio.run(mail._cycle(flaky))
            except sqlite3.OperationalError:
                pass
            else:
                raise AssertionError("the failure has to reach the cycle")
            assert mail_store.state("last_uid") == "300", "the cursor stays behind the letter"
            assert taken == ["460000000"]
            asyncio.run(mail._cycle(flaky))
    finally:
        mail._fetch_new = saved
    assert taken == ["460000000", "460000001", "460000002"], \
        "the role already queued is a repeat, the two after it are read"
    assert mail_store.state("last_uid") == "301"


def test_linkedin_switched_off_is_not_counted_as_foreign():
    """Not read, and not "не с форумов" either: a day of alerts counted there
    reads as new mail from somewhere nobody watches."""
    with linkedin_on(False):
        assert mail.examine(li_letter()) == ("li_off", None, [])
    today = store.day()
    before = store.platform_stats(today, today).get("mail", {})
    with linkedin_on(False):
        asyncio.run(mail._handle(li_letter(), 0, collecting([])))
    after = store.platform_stats(today, today)["mail"]
    assert after.get("li_off", 0) - before.get("li_off", 0) == 1
    assert after.get("foreign", 0) == before.get("foreign", 0), "LinkedIn is not a stranger"


def test_linkedin_alerts_are_feeds_after_a_restart():
    async def go():
        with linkedin_on():
            await mail._handle(li_letter(alert="5700001"), 0, collecting([]))

    asyncio.run(go())
    fresh = mail.MailSource()  # what a restart builds: nothing in memory
    assert fresh.titles()["mail:li:5700001"] == "LinkedIn · n8n · European Union"
    assert fresh.titles()["mail:n8n"] == "n8n · Jobs"
    assert any("mail:li:5700001" in line for line in fresh.describe())
    row = mail_store.recent_letters(1)[0]
    assert (row["forum"], row["subject"]) == (
        "LinkedIn · n8n · European Union", "4 из 20: Automation Engineer - Influencers")


def test_linkedin_silence_reaches_the_admins_once():
    """Counted from the last letter that was read, or from the switch-on: a
    forward broken from the first day is a silence too, and a day of letters
    refused for their signature is as quiet, for orders, as no letters."""
    sent = []

    async def alert(text):
        sent.append(text)

    long_ago = str(store.now() - mail.LI_QUIET - 60)
    store._db.execute("DELETE FROM mail_state WHERE key LIKE 'li_%'")
    store._db.commit()
    saved = notify.alert, mail._li_alerted
    notify.alert, mail._li_alerted = alert, False
    try:
        with linkedin_on():
            mail._li_arm()
            assert mail._li_quiet() is None, "switched on just now"
            mail_store.set_state(mail.LI_SINCE, long_ago)
            asyncio.run(mail._li_health())
            asyncio.run(mail._li_health())
            assert len(sent) == 1 and "LinkedIn" in sent[0], "once per silence, from day one"
            assert any("LinkedIn молчит" in line for line in mail.MailSource().vitals())

            asyncio.run(mail._handle(li_letter(signed=False, alert="5800001"), 0, collecting([])))
            assert mail._li_quiet() is not None, "a refused letter does not end the silence"
            asyncio.run(mail._handle(li_letter(alert="5800001"), 0, collecting([])))
            asyncio.run(mail._li_health())
            assert mail._li_quiet() is None and mail._li_alerted is False, "a letter read ends it"

            # Off for weeks and on again: the letters that came meanwhile are
            # not a silence.
            mail_store.set_state(mail.LI_LAST, long_ago)
            mail_store.set_state(mail.LI_SINCE, long_ago)
            with linkedin_on(False):
                mail._li_arm()
            mail._li_arm()
            assert mail._li_quiet() is None
    finally:
        notify.alert, mail._li_alerted = saved


def test_linkedin_block_it_cannot_place_is_read_alone():
    """A line LinkedIn adds above a title shifts every field by one. Guessed,
    two companies' jobs would merge under a role neither of them is, and that
    role would swallow the next one for a month."""
    promoted = (
        ("4610000001", "Promoted\nDevOps Engineer", "Acme", "Spain", ()),
        ("4610000002", "Promoted\nDevOps Engineer", "Globex", "Spain", ()),
        ("4610000003", "Integrations Lead", "Initech", "Remote", ()),
    )
    verdict, alert, posts = li_examine(li_letter(promoted, alert="5900001",
                                                 subject="“n8n”: Acme - DevOps Engineer"))
    assert verdict == "ok" and alert.shown == 3
    assert [p.external_id for p in posts] == ["4610000001", "4610000002", "4610000003"], \
        "not merged: nobody knows which line is the company"
    assert posts[0].text == "Promoted\nDevOps Engineer\nAcme\nSpain" and posts[0].author is None
    assert mail.linkedin.role_key(posts[0]) == "mail:linkedin:job:4610000001"
    assert posts[2].author == "Initech", "the usual three lines are read as before"

    # No head it knows: its lines land in the first block, which is then read
    # the same way rather than keyed under "22 new jobs match…".
    verdict, alert, posts = li_examine(li_letter(head="Your job alert for n8n\n22 new jobs match.",
                                                 alert="5900002"))
    assert verdict == "ok" and len(posts) == 4 and posts[0].author is None
    assert "Automation Engineer - Influencers" in posts[0].text


def test_linkedin_footer_never_reaches_the_feed_name():
    """Off an HTML part the head and the owner's name can share a line."""
    raw = li_letter(head="Your job alert for n8n in EU See all jobs on LinkedIn Ivan Petrov",
                    alert="5900003")
    _, alert, _ = li_examine(raw)
    assert alert.title == "LinkedIn · n8n · EU"


def test_linkedin_alert_keeps_its_name_through_a_letter_without_a_head():
    async def go(raw):
        with linkedin_on():
            await mail._handle(raw, 0, collecting([]))

    asyncio.run(go(li_letter(alert="5900004")))
    asyncio.run(go(li_letter((), head="", alert="5900004")))
    assert mail.MailSource().titles()["mail:li:5900004"] == "LinkedIn · n8n · European Union"


def test_linkedin_job_without_an_id_is_counted_and_journalled():
    jobs = (("4620000001", "Zapier Specialist", "NoIdCo", "Remote", ()),
            ("4620000002", "Make Specialist", "NoIdCo", "Remote", ()))
    raw = li_letter(jobs, alert="5900005").replace(
        b"/comm/jobs/view/4620000002/", b"/comm/jobs/redirect/")
    today = store.day()
    before = store.stats_between(today, today).get("mail:li:5900005", {})
    with linkedin_on():
        verdict = asyncio.run(mail._handle(raw, 0, collecting([])))
    assert verdict == "queued"
    after = store.stats_between(today, today)["mail:li:5900005"]
    assert after["rej:li_block"] - before.get("rej:li_block", 0) == 1
    row = journalled("mail:li:5900005", "<5900005.email_job_alert_digest_01.2@linkedin.com>")
    assert row["reason"] == "li_block"


# --- the operator's commands -------------------------------------------------

class Msg:
    """The handful of Message attributes the handlers actually touch.

    A real aiogram Message needs a Bot, an update and a chat object; the
    commands read four fields off it and answer, so this is the whole surface.
    """

    def __init__(self, user_id=7, chat_id=7, chat_type="private", thread_id=None, topic=False):
        import types as _types
        self.chat = _types.SimpleNamespace(id=chat_id, type=chat_type, title="Группа")
        self.from_user = _types.SimpleNamespace(id=user_id)
        self.message_thread_id = thread_id
        self.is_topic_message = topic
        self.replies: list[str] = []

    async def answer(self, text, **_):
        self.replies.append(text)


_real_answer_rich = bot._answer_rich


async def _rich_into_replies(m, content):
    """A rich answer lands where a plain one does, so the checks read one list.
    Anything that is not a Msg goes the real way."""
    if not isinstance(m, Msg):
        return await _real_answer_rich(m, content)
    assert balanced(content) if isinstance(content, str) else True, content
    m.replies.append(bot._plain(content))


bot._answer_rich = _rich_into_replies


def balanced(markup: str) -> bool:
    """Every tag of a rich HTML message closed, in order: Telegram refuses the
    whole message over one that is not, and the command answers nothing."""
    from html.parser import HTMLParser

    class Check(HTMLParser):
        def __init__(self):
            super().__init__()
            self.open, self.ok = [], True

        def handle_starttag(self, tag, attrs):
            if tag not in {"br", "hr"}:
                self.open.append(tag)

        def handle_endtag(self, tag):
            self.ok = self.ok and bool(self.open) and self.open.pop() == tag

    check = Check()
    check.feed(markup)
    check.close()
    return check.ok and not check.open


def args(text: str):
    """CommandObject as the handlers read it — only `.args` is ever touched."""
    import types as _types
    return _types.SimpleNamespace(args=text)


def test_status_answers_the_question_that_used_to_need_ssh():
    """Every number /status prints comes from somewhere that already knew it —
    the point of the command is that nobody has to open journald to read them."""
    saved = dict(registry.health)
    registry.health.clear()
    try:
        registry.beat("reddit")
        broken = registry._state("mail")
        broken.update(started_at=time.time() - 3600, restarts=3,
                      error="IMAP4.error: AUTHENTICATIONFAILED")
        text = "\n".join(bot.status_lines())

        assert "reddit" in text and "mail" in text, "every supervised source is named"
        assert "перезапусков: 3" in text, "a source that keeps dying says how often"
        assert "AUTHENTICATIONFAILED" in text, "and why, without opening the log"
        assert "успешный опрос" in text, "the heartbeat is what tells quiet from dead"
        assert "DRY_RUN" in text, "the one setting that looks exactly like no orders"
        assert "очередь 0" in text, "queue depth comes from the pipeline itself"
        assert bot.BOT_TOKEN not in text and cfg.llm_api_key not in text, \
            "a secret must never reach a chat that outlives it"
        assert "BOT_TOKEN задан" in text, "only whether it is set"
        whole = "".join(bot.status_lines())
        assert balanced(whole) and "<details>" in whole, "the configuration is collapsed"
        assert "<mark>🧪" not in whole, "no banner while cards go out"

        # Collapsed, the configuration's "DRY_RUN: да" is out of sight: the
        # banner above it all is what says that no card is going out.
        import types as _types

        from aiogram.exceptions import TelegramBadRequest
        saved_dry, cfg.dry_run = cfg.dry_run, True
        try:
            whole = "".join(bot.status_lines())
        finally:
            cfg.dry_run = saved_dry
        assert 0 <= whole.find("<mark>🧪 DRY_RUN") < whole.find("<details>"), whole

        # And the real way out, refused as rich: the same words arrive as
        # text, in the topic the command was asked in, no tag left in them.
        sent = []

        async def refuse(*a, **kw):
            raise TelegramBadRequest(method=None, message="unknown method")

        async def keep(chat_id, thread_id, text, markup=None):
            sent.append((chat_id, thread_id, text))
            return object()

        saved_bot, saved_send = bot.bot, bot._send
        bot.bot, bot._send = _types.SimpleNamespace(send_rich_message=refuse), keep
        try:
            asyncio.run(_real_answer_rich(Msg(chat_id=-100, thread_id=5, topic=True), whole))
            asyncio.run(_real_answer_rich(Msg(chat_id=-100, thread_id=5, topic=False), "<p>x</p>"))
        finally:
            bot.bot, bot._send = saved_bot, saved_send
        (chat, thread, flat), plain_group = sent[0], sent[-1]
        assert (chat, thread) == (-100, 5) and plain_group[1] == 0, \
            "a topic's reply stays in it; a reply in a plain group is no topic"
        assert "🧪 DRY_RUN" in flat and "AUTHENTICATIONFAILED" in flat and "<li>" not in flat
    finally:
        registry.health.clear()
        registry.health.update(saved)


def test_supervise_shouts_when_a_source_will_not_stay_up():
    """/status only answers when somebody asks it, and nobody asks until the
    orders have already stopped."""
    class Broken:
        name = "broken"
        runs = 0

        async def run(self, sink):
            Broken.runs += 1
            raise RuntimeError("reddit said no")

    sent = []

    async def catch(text):
        sent.append(text)

    async def go():
        task = asyncio.create_task(registry.supervise(Broken(), None))
        for _ in range(2000):
            if Broken.runs >= 4:
                break
            await asyncio.sleep(0)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    quiet = logging.getLogger("src.tgparser.core.registry")
    level, saved_min, saved_max = quiet.level, registry.RESTART_MIN, registry.RESTART_MAX
    saved_alert, saved_health = notify.alert, dict(registry.health)
    quiet.setLevel(logging.CRITICAL)
    registry.RESTART_MIN = registry.RESTART_MAX = 0.0
    notify.alert = catch
    try:
        asyncio.run(go())
    finally:
        quiet.setLevel(level)
        registry.RESTART_MIN, registry.RESTART_MAX = saved_min, saved_max
        notify.alert = saved_alert
        state = registry.health.pop("broken", {})
        registry.health.update(saved_health)

    assert Broken.runs >= 4, "the supervisor keeps restarting it"
    assert len(sent) == 1, "one alert per run of crashes, not one per crash"
    assert "broken" in sent[0] and "reddit said no" in sent[0]
    assert state["restarts"] >= 4 and state["fails"] >= 4, "and /status keeps the count"


def test_the_log_buffer_keeps_one_line_per_record():
    """A traceback is dozens of lines and would push the rest of the tail out
    for nothing: what the bot has to answer is which error it was."""
    logs.setup()
    logs.BUFFER.clear()
    logging.getLogger("tgparser.sources.reddit.rss").warning("429 from reddit")
    try:
        raise ValueError("boom")
    except ValueError:
        logging.getLogger("tgparser.core.pipeline").exception("stage 2 died")

    assert len(logs.BUFFER) == 2, "the ring handler is installed by setup()"
    only_reddit = logs.tail("reddit")
    assert len(only_reddit) == 1 and "429 from reddit" in only_reddit[0]
    assert "sources.reddit.rss" in only_reddit[0], "the line says which module said it"
    trace = logs.tail("pipeline")[0]
    assert "ValueError: boom" in trace, "the exception survives"
    assert "\n" not in trace and "Traceback" not in trace, "the frames do not"
    assert set(logs.services()) == {"reddit", "pipeline"}
    assert logs.as_block(["<b>x"]) == "<pre>&lt;b&gt;x</pre>", "logs are escaped, not parsed"

    for i in range(logs.BUFFER_SIZE + 10):
        logging.getLogger("tgparser.core.llm").info("line %d", i)
    assert len(logs.BUFFER) == logs.BUFFER_SIZE, "the buffer is bounded"
    assert len(logs.tail("", 5)) == 5, "and the tail is the newest end of it"
    logs.BUFFER.clear()


def test_stats_gives_every_platform_its_own_message():
    """One table of 25 rows, shared round-robin between twenty chats and fifty
    subreddits, showed half of neither."""
    data = {f"telegram:{-1000 - i}": {"seen": 90 - i, "orders": 9} for i in range(20)}
    data.update({f"reddit:sub{i}": {"seen": 3} for i in range(reddit.MAX_SUBS)})
    data["mail:n8n"] = {"seen": 2, "orders": 1}

    reports = bot.render_stats("Итоги", data, {}, [], {"reddit": {"poll": 5}}, "стек за 7 дн.")
    first, *platforms = map(bot._plain, reports)
    heads = [text.split("\n")[0] for text in platforms]
    # SOURCES (telegram, here) first, the rest by key: a platform is where it
    # was yesterday, whichever of them had the busier day.
    assert heads == ["Telegram · Итоги", "Почта · Итоги", "Reddit · Итоги"], heads
    assert "telegram:" not in first and "Платформа" in first, "the first one is the totals"
    assert "стек за 7 дн." in first, "a long range admits the stack line is shorter"
    reddit_text = next(t for t in platforms if t.startswith("Reddit"))
    assert all(f"reddit:sub{i} " in reddit_text for i in range(reddit.MAX_SUBS)), \
        "every subreddit gets its row"
    assert "Показаны" not in reddit_text and "опросов · 5" in reddit_text
    assert "Чат" in platforms[0], "Telegram has columns of its own too"


def test_stats_rank_the_feeds_that_were_written_to_first():
    """Orders found is a feed's promise; orders written to is what it gave."""
    data = {"reddit:busy": {"seen": 90, "orders": 6}, "reddit:paid": {"seen": 9, "orders": 1,
                                                                      "pitched": 1}}
    text = bot._plain(bot.render_platform_stats("reddit", "Reddit", data, {}, {}, {}))
    assert text.index("reddit:paid") < text.index("reddit:busy"), text
    assert "Отписали" in text and "отписали 1" in text


def test_stats_for_one_source_shows_what_the_table_has_no_room_for():
    """Five columns describe the Telegram pipeline. cheap, smart, replies,
    dupes and dropped were counted per source and shown only as a grand total."""
    data = {"mail:n8n": {"seen": 9, "passed": 4, "dupes": 2, "dropped": 3, "rej:self_promo": 3}}
    blocks = bot.render_source_stats(
        "«mail» за 7 дн.", data, {"mail:n8n": "n8n · Jobs"},
        {"2026-01-01": {"seen": 9, "orders": 1}, "2026-01-02": {"seen": 0}},
    )
    text = bot._plain(blocks)
    assert "n8n · Jobs" in text and "mail:n8n" in text, "the key too, to feed it back to /stats"
    assert "дублей · 2" in text and "мимо · 3" in text, "counters the wide table has no column for"
    assert "самопиар или резюме · 3" in text, "and the reject buckets of this feed alone"
    assert "01.01" in text and "02.01" in text, "day rows say when a feed went quiet"
    assert "ничего не найдено" in bot._plain(bot.render_source_stats("x", {}, {}, {})).lower()


def test_stats_by_day_does_not_let_live_days_cover_for_dead_ones():
    feed = "demo:daily"
    conn = store.conn()
    conn.executemany(
        "INSERT OR REPLACE INTO stats (day, source, kind, n) VALUES (?,?,?,?)",
        [("2026-03-01", feed, "seen", 5), ("2026-03-02", feed, "seen", 0),
         ("2026-03-01", "telegram:-1", "seen", 2)],
    )
    conn.commit()
    try:
        both = store.stats_by_day("2026-03-01", "2026-03-02")
        assert both["2026-03-01"]["seen"] == 7, "days sum across every feed"
        assert both["2026-03-02"]["seen"] == 0, "a dead day is a row, not a missing one"
        one = store.stats_by_day("2026-03-01", "2026-03-02", [feed])
        assert one["2026-03-01"]["seen"] == 5, "and can be narrowed to one feed"
        assert store.stats_by_day("2026-03-01", "2026-03-02", []) == {}, \
            "an empty filter is an empty answer, not invalid SQL"
    finally:
        conn.execute("DELETE FROM stats WHERE day IN ('2026-03-01','2026-03-02')")
        conn.commit()


def test_stats_routes_a_number_a_word_and_a_source_key():
    captured = []

    async def catch_rich(chat_id, thread_id, blocks):
        captured.append(bot._plain(blocks))

    store.bump("demo:routed", "seen", 4)
    store.bump(store.GLOBAL, "llm:nim:routed-model", 3)
    saved = bot._send_rich
    bot._send_rich = catch_rich
    try:
        asyncio.run(bot.cmd_stats(Msg(), args("")))
        assert captured[0].startswith("Статистика за сегодня"), "the totals"
        assert "routed-model · nim · 3" in captured[0], "and who answered them"
        assert any(c.startswith("demo · Статистика за сегодня") for c in captured), \
            "then each platform"

        asyncio.run(bot.cmd_stats(Msg(), args("7 дни")))
        assert "по дням" in captured[-1] and bot._day(store.day()) in captured[-1]

        asyncio.run(bot.cmd_stats(Msg(), args("demo:routed")))
        assert "demo:routed" in captured[-1] and "прочитано · 4" in captured[-1]

        missing = Msg()
        asyncio.run(bot.cmd_stats(missing, args("нетакого")))
        assert "ничего не нашлось" in missing.replies[0], "a typo gets an answer, not an empty table"
    finally:
        bot._send_rich = saved


def test_mail_journal_reads_the_database_and_nothing_else():
    """A command that opened its own IMAP connection would add logins and
    fetches outside the schedule; every row here was read by a scheduled cycle."""
    sink = collecting([])
    conn = store.conn()
    conn.execute("DELETE FROM mail_log")
    conn.commit()
    asyncio.run(mail._handle(letter(x_discourse_topic_id="9001"), 42, sink))
    asyncio.run(mail._handle(
        letter(subject="[n8n Community] [For Hire] Python dev", x_discourse_topic_id="9002"), 0, sink
    ))
    # Not from a watched forum: never counted against one, never journalled.
    asyncio.run(mail._handle(b"Subject: password reset\r\n\r\nhello", 0, sink))

    rows = mail_store.recent_letters(10)
    assert len(rows) == 2, "only letters from a watched forum are kept"
    assert rows[0]["verdict"] == "self_promo", "newest first"
    assert rows[1]["uid"] == 42 and rows[1]["subject"], "a queued topic keeps its title"
    assert rows[1]["topic_id"] == "9001" and rows[1]["sender"] == "acme_ops"

    lines = mail.MailSource().letters(10)
    assert any("рекламирует" in line for line in lines), "a verdict with no title still reads"
    assert all("<pre" not in line for line in lines)

    for i in range(mail_store.LOG_KEEP + 5):
        mail_store.log_letter("n8n · Jobs", "reply", uid=i)
    kept = conn.execute("SELECT COUNT(*) n FROM mail_log").fetchone()["n"]
    assert kept == mail_store.LOG_KEEP, "letters are personal data; the journal is a tail"
    conn.execute("DELETE FROM mail_log")
    conn.commit()


def test_mail_command_says_why_it_is_empty():
    m = Msg()
    asyncio.run(bot.cmd_mail(m, args("")))
    assert "не включён" in m.replies[0], "an empty journal has two causes, and both are named"


def test_list_survives_a_wall_of_chats():
    """The only message the bot assembled and sent past _clip. Forty chats put
    it over 4096 characters, aiogram raised, and the command answered nothing.
    And a full list of subreddits is past one rich message's 500 blocks, so it
    comes in parts, the legend under the last."""
    for i in range(60):
        store.add_target(-100000 - i, 0, f"Чат с довольно длинным названием номер {i}")
    m = Msg()
    try:
        with subreddits(*(f"wallsub{i}" for i in range(reddit.MAX_SUBS))):
            saved = bot.describe_sources, bot.sources_legend
            source = reddit.RedditSource()
            bot.describe_sources = lambda: {"reddit": source.describe()}
            bot.sources_legend = lambda: {"reddit": source.legend()}
            try:
                asyncio.run(bot.cmd_list(m, args("")))
                only = Msg()
                asyncio.run(bot.cmd_list(only, args("reddit")))
                typo = Msg()
                asyncio.run(bot.cmd_list(typo, args("hackernews")))
            finally:
                bot.describe_sources, bot.sources_legend = saved
    finally:
        for i in range(60):
            store.remove_target(-100000 - i, 0)
    assert len(m.replies) == 3, "reddit in two parts, then the topics"
    for page in m.replies:
        # Rich: 32768 characters and 500 blocks — a list item and the
        # paragraph inside it are two.
        assert len(page) < 32768 and 2 * page.count("<li>") + 10 < 500, len(page)
        assert balanced(page), "a tag left open is a message Telegram refuses whole"
    everything = "\n".join(m.replies)
    assert "-100000" in everything, "a bound chat prints the id needed to unbind it"
    assert all(f"r/wallsub{i} " in everything for i in range(reddit.MAX_SUBS)), \
        "every subreddit on a full list, not the first forty-odd"
    assert "/remove r/имя" in everything, "and the legend under the list survives too"
    assert "Личные подписки" in m.replies[-1], "topics and subscriptions come last"
    assert m.replies[0].startswith("<h3>👽 Reddit"), "a platform opens its own message"
    assert " · 1/2</h3>" in m.replies[0] and m.replies[1].startswith("<h3>👽 Reddit") \
        and " · 2/2</h3>" in m.replies[1], "and the next part says it goes on"
    assert "/remove r/имя" not in m.replies[0] and "/remove r/имя" in m.replies[1], \
        "the legend once, under the last part"
    listed = [name for page in m.replies[:2] for name in re.findall(r"r/wallsub\d+", page)]
    assert len(listed) == len(set(listed)) == reddit.MAX_SUBS, "none twice"

    # Long lines split on characters before they reach LIST_ITEMS.
    wide = [f"{i:03d}" + "x" * 397 for i in range(100)]
    parts = bot._list_parts(wide)
    assert [len(p) for p in parts] == [73, 27] and sum(parts, []) == wide, \
        [len(p) for p in parts]
    assert all(sum(len(x) + 9 for x in p) <= bot.LIST_CHARS for p in parts)
    assert bot._list_parts([]) == [[]], "nothing still says it is empty"

    alone = "\n".join(only.replies)
    assert "r/wallsub0 " in alone and "Ветки" not in alone, "/list reddit is reddit alone"
    assert "Нет платформы" in typo.replies[0] and "reddit" in typo.replies[0], \
        "an unknown name says which ones there are"


def test_status_shows_the_drop_gate_as_it_runs():
    """A typo in DROP_REASONS is ignored by the gate, so /status showing the
    raw list reported a gate that was not there."""
    saved = cfg.drop_reasons, llm.DROP_REASONS
    cfg.drop_reasons = frozenset({"not-dev", "ad"})
    llm.DROP_REASONS = frozenset(x for x in cfg.drop_reasons if x in llm.REJECT_REASONS)
    try:
        admin = Msg(user_id=7)
        asyncio.run(bot.cmd_status(admin))
    finally:
        cfg.drop_reasons, llm.DROP_REASONS = saved
    assert "не доставляются: ad · не понял: not-dev" in admin.replies[0], admin.replies[0]


def test_a_command_tells_a_stranger_that_it_exists():
    """Every admin command used to exit through a bare `return`: from the other
    side that is indistinguishable from a typo."""
    stranger = Msg(user_id=999)
    asyncio.run(bot.cmd_status(stranger))
    assert "только для админов" in stranger.replies[0]

    admin = Msg(user_id=7)
    asyncio.run(bot.cmd_status(admin))
    assert "Статус" in admin.replies[0]


def test_help_names_every_command_and_works_in_a_group():
    text = bot.help_text(admin=True)
    for name, _ in bot.PUBLIC_COMMANDS + bot.ADMIN_COMMANDS:
        assert f"/{name}" in text, f"/{name} is offered in the menu but not in /help"
    assert "/status" not in bot.help_text(admin=False), "admin commands stay admin"

    group = Msg(user_id=7, chat_id=-1009, chat_type="supergroup")
    asyncio.run(bot.cmd_start(group, args(None)))
    assert "личк" in group.replies[0], "a group /start no longer answers with silence"
    assert 7 not in store.list_subscribers(), "and does not subscribe the group either"

    asyncio.run(bot.cmd_help(group))
    assert "Команды" in group.replies[-1], "help is the one справка a group has"
    assert balanced(bot.help_text(admin=True)) and balanced(bot.help_text(admin=False))


def test_text_link_sends_the_message_and_subscribes_nobody():
    """The card's text link is a signed `/start text_<id>_<sig>`. Whoever taps
    it in a group feed wants that one message — not every order in their DM
    from then on — and nobody gets one by counting ids up from one."""
    from aiogram import Bot
    from aiogram.types import Chat, Message, Update, User

    long = "Нужен бот & мини-апп 🚀. " + "Требования к боту 🔥. " * 400
    order_id = store.insert_order(
        "text link fixture", {"role": "Бот-разработчик"}, ["https://t.me/c/9/1"], text=long
    )
    bare = store.insert_order("text link fixture old", {"role": "Старый заказ"}, ["l"])
    signed = bot.text_ref(order_id)
    them = Msg(user_id=5151, chat_id=5151)
    for ref in (signed, bot.text_ref(bare), bot.text_ref(999999)):
        asyncio.run(bot.cmd_start(them, args(ref)))
    whole, old, gone = them.replies
    assert "Бот-разработчик" in whole and "бот &amp; мини-апп" in whole
    assert 'href="https://t.me/c/9/1"' in whole, "and where it was posted"
    assert len(whole.encode("utf-16-le")) // 2 <= 4096, \
        "a long post is cut to Telegram's limit even counted in UTF-16, emoji and all"
    assert whole.endswith("…"), "and says it was cut"
    assert "не сохранён" in old, "an order from before the text was kept says so"
    assert "не найден" in gone, "a signed link to a pruned order"

    forged = (f"text_{order_id}", f"{signed[:-1]}0" if signed[-1] != "0" else f"{signed[:-1]}1",
              f"text_{bare}_{signed.rsplit('_', 1)[1]}", "text_²_000000000000",
              "text_99999999999999999999_000000000000", "text_abc")
    them.replies.clear()
    for ref in forged:
        asyncio.run(bot.cmd_start(them, args(ref)))
    assert len(them.replies) == len(forged)
    assert all("не подходит" in reply for reply in them.replies), \
        "an unsigned, tampered or borrowed signature reads nothing, and never crashes"
    assert 5151 not in store.list_subscribers(), "a tap on a card is not a subscription"
    asyncio.run(bot.cmd_start(them, args(None)))
    assert 5151 in store.list_subscribers(), "a plain /start still subscribes"
    store.remove_subscriber(5151)

    # Once through the real dispatcher: that the deep link's argument reaches
    # the handler is the part that only breaks in production otherwise.
    answers = []

    class FakeBot(Bot):
        async def __call__(self, method, request_timeout=None):
            answers.append(getattr(method, "text", None))
            return True

    fake = FakeBot(token=os.environ["BOT_TOKEN"])
    user = User(id=5152, is_bot=False, first_name="Ops")

    async def tap():
        await bot.dp.feed_update(fake, Update(update_id=1, message=Message(
            message_id=1, date=datetime.now(), chat=Chat(id=5152, type="private"),
            from_user=user, text=f"/start {signed}",
        )))
        await fake.session.close()

    asyncio.run(tap())
    assert answers and "Бот-разработчик" in answers[0]
    assert 5152 not in store.list_subscribers()


def test_bind_promises_only_what_it_can_deliver():
    """"Привязано" used to mean "written down": the first card then failed and
    _send dropped the binding silently, so the feed simply never started."""
    refused = Msg(user_id=7, chat_id=-1002, chat_type="supergroup", thread_id=9, topic=True)

    async def no(chat_id, thread_id, text, markup=None):
        return None

    async def yes(chat_id, thread_id, text, markup=None):
        return object()

    saved = bot._send
    try:
        bot._send = no
        asyncio.run(bot.cmd_bind(refused, args("")))
        assert "Не привязано" in refused.replies[0]
        assert (-1002, 9) not in bot._destinations(), "nothing is written down on a refusal"

        bound = Msg(user_id=7, chat_id=-1002, chat_type="supergroup", thread_id=9, topic=True)
        bot._send = yes
        asyncio.run(bot.cmd_bind(bound, args("")))
        assert "Привязано" in bound.replies[0]
        assert (-1002, 9) in bot._destinations()

        moved = Msg(user_id=7, chat_id=-1002, chat_type="supergroup", thread_id=9, topic=True)
        asyncio.run(bot.cmd_bind(moved, args("Vacancies")))
        assert "Перепривязано" in moved.replies[0] and "заказы сюда больше не придут" \
            in moved.replies[0], "an orders topic never stops getting orders unannounced"
        assert bot._destinations("v") == [(-1002, 9)], "a topic carries one feed: moved"
        assert (-1002, 9) not in bot._destinations(), "and out of the orders' feed"

        typo = Msg(user_id=7, chat_id=-1003, chat_type="supergroup", thread_id=4, topic=True)
        asyncio.run(bot.cmd_bind(typo, args("vacancy")))
        assert "/bind vacancies" in typo.replies[0], "a word it does not know: how to say it"
        assert not store.list_targets() or all(t["chat_id"] != -1003 for t in store.list_targets())
    finally:
        bot._send = saved
        store.remove_target(-1002, 9)


def test_a_destination_that_is_gone_tells_the_admins():
    """The feed used to stop arriving in a group with no explanation anywhere
    but the log — and the alert must not chase its own tail doing it."""
    import types as _types

    from aiogram.exceptions import TelegramForbiddenError

    alerts = []

    async def refuse(chat_id, text, **_):
        raise TelegramForbiddenError(method=None, message="bot was kicked")

    async def catch(text):
        alerts.append(text)

    store.add_target(-100777, 5, "Ушедшая группа")
    saved_bot, saved_alert = bot.bot, bot.alert
    bot.bot = _types.SimpleNamespace(send_message=refuse)
    bot.alert = catch
    try:
        asyncio.run(bot._send(-100777, 5, "карточка"))
        assert alerts and "Отвалилась доставка" in alerts[0]
        assert (-100777, 5) not in bot._destinations(), "the dead destination is dropped"

        alerts.clear()
        asyncio.run(bot._send(-100777, 5, "карточка"))
        assert alerts == [], \
            "nothing was dropped this time, which is what stops alert() recursing"
    finally:
        bot.bot, bot.alert = saved_bot, saved_alert
        store.remove_target(-100777, 5)


def test_last_redraws_the_newest_orders():
    cards = []

    async def catch(chat_id, thread_id, text, markup=None):
        cards.append(text)
        return object()

    first = store.insert_order("n1", dict(ORDER, role="Самый старый"), ["https://t.me/a/1"])
    newest = store.insert_order("n2", dict(BOT_ORDER, reply="привет"), ["https://t.me/a/2"])
    store.pitch(newest, {"by": 5, "name": "Ops", "at": store.now()})
    saved = bot._send
    bot._send = catch
    try:
        m = Msg()
        asyncio.run(bot.cmd_last(m, args("2")))
    finally:
        bot._send = saved

    assert len(cards) == 2, "two asked for, two redrawn"
    assert "Telegram-ботов" in cards[-1], "the newest card ends up at the bottom"
    assert "📨 Отписано: Ops" in cards[-1] and "Отписано" not in cards[0], \
        "a redrawn card keeps its mark"
    assert store.last_orders(1)[0]["id"] > first, "and last_orders is newest first"


def test_logs_command_answers_even_with_an_empty_buffer():
    logs.setup()  # the service calls this at startup; nothing is buffered before it
    logs.BUFFER.clear()
    empty = Msg()
    asyncio.run(bot.cmd_logs(empty, args("reddit")))
    assert "Ничего не записано" in empty.replies[0]

    logging.getLogger("tgparser.sources.mail.adapter").warning("mailbox cycle failed")
    m = Msg()
    asyncio.run(bot.cmd_logs(m, args("mail 5")))
    assert "<pre>" in m.replies[0] and "mailbox cycle failed" in m.replies[0]
    assert len(m.replies[0]) <= 4096

    # The tail Telegram actually gets asked for. Thirty real error lines are
    # already over 4096, and the clip used to take `</pre>` off the end with
    # them: the send was refused whole and /logs answered nothing.
    for i in range(40):
        logging.getLogger("tgparser.sources.reddit.rss").warning(
            "reddit: giving up after 3 attempts: %s", "HTTP 429: " + "x" * 300
        )
    loud = Msg()
    asyncio.run(bot.cmd_logs(loud, args("reddit 30")))
    assert len(loud.replies[0]) <= 4096, "still inside the limit"
    assert loud.replies[0].endswith("</pre>"), "and still a block Telegram will parse"
    assert loud.replies[0].count("<pre>") == 1
    assert "строк: " in loud.replies[0], "the header counts what survived, not what was asked"
    logs.BUFFER.clear()


def test_the_log_answers_why_a_source_produced_nothing():
    """«Работает ли источник», «почему не работает», «что менять» — из /logs.

    Every stage used to keep its verdict to itself: a message the strict gate
    threw away, an order that opened a card, and a card that reached nobody all
    left the same trace in the log, which was none at all. /status only ever
    answered the first of the three, and only as "the poll came back".
    """
    logs.setup()
    logs.BUFFER.clear()
    source = reader.source_key(-1077)
    # Its own role and description: ORDER is already in the table from the tests
    # above, and a fuzzy duplicate would never reach the line being checked.
    fresh = dict(ORDER, role="Инженер наблюдаемости", stack=["logging"],
                 description="Нужно привести логи парсера к одному формату.")

    async def fake_parse(context, candidate, about=""):
        if candidate == "реклама курсов":
            return dict(fresh, tier="b", reject="ad", is_order=True)
        return dict(fresh, tier="a", reject=None, is_order=True)

    async def fake_draft(payload, text):
        return None

    saved = llm.parse, llm.draft_reply, notify.deliver, bot._destinations
    llm.parse, llm.draft_reply, notify.deliver = fake_parse, fake_draft, bot.deliver
    # Nothing bound and nobody subscribed: the state a fresh deployment is in,
    # and the one that looks exactly like "the sources found nothing today".
    bot._destinations = lambda tier="a": []
    try:
        asyncio.run(pipeline._handle(post(source, "1", "реклама курсов", "https://t.me/c/7/1")))
        asyncio.run(pipeline._handle(post(
            source, "2", "Нужен человек привести логи в порядок.", "https://t.me/c/7/2"
        )))
    finally:
        llm.parse, llm.draft_reply, notify.deliver, bot._destinations = saved

    tail = "\n".join(logs.tail("", 40))
    assert f"{source}: rejected as ad, not delivered" in tail, \
        "why it was thrown away, and which feed threw it"
    assert f"from {source} · tier a" in tail and "Инженер наблюдаемости" in tail, \
        "and what it found when it did find something"
    assert "reached no destination" in tail and "/bind" in tail, \
        "a card that went nowhere has to name the command that fixes it"
    assert all(line.count(source) <= 1 for line in logs.tail("", 40)), \
        "each line names the feed once — the logger name is the prefix already"
    logs.BUFFER.clear()


# --- subreddits from the bot, and the numbers behind reddit and mail ---------

class Probe:
    """rss.Reddit as the /add check sees it: one listing, or one refusal — or,
    as a tuple, one of those per check in turn."""

    outcome: object = []
    made: list = []

    def __init__(self, subreddits=(), **kw):
        Probe.made.append((tuple(subreddits), kw))
        self.errors = Counter()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def entries(self, after=""):
        Probe.made[-1] = Probe.made[-1] + (asyncio.get_running_loop().time(),)
        outcome = Probe.outcome
        if isinstance(outcome, tuple):
            outcome, Probe.outcome = outcome[0], outcome[1:]
        if isinstance(outcome, Exception):
            self.errors[outcome.kind] += 1
            raise outcome
        return outcome


def requested(made: list) -> list:
    """The probes that actually went out — entries() stamps its time on them."""
    return [probe for probe in made if len(probe) > 2]


@contextlib.contextmanager
def probing(outcome):
    saved = reddit.Reddit
    reddit.Reddit, Probe.outcome, Probe.made = Probe, outcome, []
    try:
        yield Probe.made
    finally:
        reddit.Reddit = saved


def test_subreddits_are_managed_from_the_bot_and_need_no_restart():
    """The list lives in the database, not in .env: /add and /remove change
    what the very next poll asks for, and a restart changes nothing."""
    source = reddit.RedditSource()
    newest = dict(rss.parse(FEED)[0], created_utc=iso(time.time() - 7200))
    with subreddits(), probing([newest]) as made:
        answer = asyncio.run(source.add("r/Forhire"))
        assert answer.startswith("Добавлен r/forhire"), answer
        assert "Django dev" in answer and "2ч назад" in answer, \
            "the check already fetched the newest post, so the answer names it"
        assert made[0][0] == ("forhire",)
        assert made[0][1]["follow_redirects"] is False and made[0][1]["retries"] == 0, \
            "one request, no retries, and a redirect to the search page is an answer"
        assert set(reddit_store.subreddits()) == {"forhire"}

        again = asyncio.run(source.add("https://www.reddit.com/r/forhire/"))
        assert "уже в списке" in again and len(made) == 1, "and asked Reddit nothing"
        for bad in ("r/_nope", "r/a", "r/" + "x" * 22, "r/кириллица"):
            assert "не имя сабреддита" in asyncio.run(source.add(bad)), bad
        assert len(made) == 1, "a name Reddit cannot have is refused without asking it"

        feed = FakeFeed([])
        asyncio.run(source._poll(feed, pipeline.sink))
        asyncio.run(source.add("r/slavelabour"))
        asyncio.run(source._poll(feed, pipeline.sink))
        assert feed.asked == [("forhire",), ("forhire", "slavelabour")], \
            "each poll asks for the list as it is now"
        assert reddit.RedditSource().titles() == {
            "reddit:forhire": "r/forhire", "reddit:slavelabour": "r/slavelabour",
        }, "a fresh source object — a restart — reads the same list"

        assert asyncio.run(source.drop("reddit:forhire")).startswith("Удалён r/forhire"), \
            "the key /list prints is enough to remove it"
        asyncio.run(source._poll(feed, pipeline.sink))
        assert feed.asked[-1] == ("slavelabour",)

        last = asyncio.run(source.drop("r/slavelabour"))
        assert "не осталось" in last, last
        asyncio.run(source._poll(feed, pipeline.sink))
        assert len(feed.asked) == 3, "an empty list is not a request to Reddit"
        assert "нет в списке" in asyncio.run(source.drop("r/slavelabour"))
        assert any("/add r/" in line for line in source.vitals()), "/status says how to start"


def redirected(to: str) -> rss.RedditFatal:
    exc = rss.RedditFatal(f"HTTP 302: redirected to {to}", kind="redirect", status=302)
    exc.location = to
    return exc


def test_reddit_add_refuses_what_it_cannot_read():
    """A subreddit that is not there, private or banned is refused with the
    reason, and so is one Reddit would not answer about — the admin asked for
    a checked list, not a hopeful one."""
    source = reddit.RedditSource()
    cases = (
        (rss.RedditFatal('HTTP 404: {"reason": "banned", "error": 404}', status=404), "забанен"),
        (rss.RedditFatal('HTTP 403: {"reason": "private", "error": 403}', status=403),
         "приватный"),
        (rss.RedditFatal("HTTP 404: Not Found", status=404), "такого сабреддита нет"),
        (redirected("https://www.reddit.com/subreddits/search?q=somesub"),
         "такого сабреддита нет"),
        (redirected("https://www.reddit.com/over18?dest=https%3A%2F%2Fwww.reddit.com%2Fr%2Fx"),
         "другую страницу"),
        (rss.RedditError("HTTP 429: slow down", kind="429", status=429), "Не удалось проверить"),
        (rss.RedditError("not an Atom feed", kind="notfeed"), "попробуй через пару минут"),
    )
    today = store.day()
    before = store.platform_stats(today, today).get("reddit", {})
    with subreddits():
        for outcome, expected in cases:
            with probing(outcome):
                answer = asyncio.run(source.add("r/somesub"))
            assert expected in answer, (expected, answer)
            assert reddit_store.subreddits() == {}, f"nothing is added on {answer!r}"
            assert isinstance(answer, registry.Later) == (not isinstance(outcome, rss.RedditFatal)), \
                f"only a refusal waiting cannot fix is final: {answer!r}"
    after = store.platform_stats(today, today)["reddit"]
    assert after.get("err:429", 0) - before.get("err:429", 0) == 1, \
        "a check spends the same budget a poll does, and is counted with them"

    class Resp:
        status, headers = 302, {"Location": "https://www.reddit.com/subreddits/search?q=x"}

    try:
        rss.Reddit._raise_for_status(Resp(), "")
    except rss.RedditFatal as exc:
        assert exc.kind == "redirect" and "/subreddits/search" in exc.location
    else:
        raise AssertionError("a redirect is where Reddit sends a name it does not know")

    with subreddits(*(f"sub{i}" for i in range(reddit.MAX_SUBS))), probing([]) as made:
        full = asyncio.run(source.add("r/onemore"))
        assert "потолок" in full and made == [], "one past the cap is refused before asking Reddit"
        assert len(reddit_store.subreddits()) == reddit.MAX_SUBS


def test_reddit_check_and_poll_keep_their_distance():
    """Production's anonymous budget is about one request a minute. A check
    squeezed in right behind a poll is a 429 and a refusal nobody earned."""
    source = reddit.RedditSource()
    polled = []

    class Feed(FakeFeed):
        async def entries(self, after=""):
            polled.append(asyncio.get_running_loop().time())
            return []

    async def go():
        await source.add("r/gapsub")
        await source._poll(Feed([]), pipeline.sink)

    saved = reddit.REQUEST_GAP
    reddit.REQUEST_GAP = 0.2
    try:
        with subreddits(), probing([]) as made:
            asyncio.run(go())
    finally:
        reddit.REQUEST_GAP = saved
    checked = made[0][2]
    assert polled[0] - checked >= 0.2, f"only {polled[0] - checked:.3f}s between two requests"


def test_reddit_check_neither_knocks_inside_a_named_wait_nor_waits_for_ever():
    """A poll that got `Retry-After: 600` gives up at once, and the /add after
    it used to go straight out inside that window — the step from a 429 to the
    anti-bot wall. And a check stuck behind a poll sitting out its backoff kept
    the admin without an answer for minutes."""
    source = reddit.RedditSource()
    throttled = rss.RedditError("giving up after 1 attempts: HTTP 429", kind="429")
    throttled.retry_after = 600.0
    with subreddits("forhire"), probing([]) as made:
        asyncio.run(source._poll(FakeFeed(throttled), pipeline.sink))
        named = asyncio.run(source.add("r/waitsub"))
        assert set(reddit_store.subreddits()) == {"forhire"}, "and nothing was added"
    assert not requested(made) and "не беспокоить" in named, named

    polled = []

    class Feed(FakeFeed):
        async def entries(self, after=""):
            polled.append(asyncio.get_running_loop().time())
            await asyncio.sleep(0.3)
            return []

    async def poll_waits_out_the_break():
        loop = asyncio.get_running_loop()
        waiting = reddit.RedditSource()
        waiting._not_before = loop.time() + 0.2
        started = loop.time()
        await waiting._poll(Feed([]), pipeline.sink)
        return polled[-1] - started

    async def check_behind_a_long_poll():
        busy = reddit.RedditSource()
        poll = asyncio.create_task(busy._poll(Feed([]), pipeline.sink))
        await asyncio.sleep(0.05)
        answer = await busy.add("r/busysub")
        await poll
        return answer

    saved = reddit.PROBE_PATIENCE
    reddit.PROBE_PATIENCE = 0.1
    try:
        with subreddits("forhire"), probing([]) as made:
            assert asyncio.run(poll_waits_out_the_break()) >= 0.2, \
                "the next poll sits out what Reddit asked for too"
            busy = asyncio.run(check_behind_a_long_poll())
    finally:
        reddit.PROBE_PATIENCE = saved
    assert not requested(made) and "идёт опрос" in busy, busy
    assert isinstance(busy, registry.Later) and isinstance(named, registry.Later)

    gave_up = []

    async def refuse(after=""):
        raise throttled

    api = rss.Reddit(("forhire",), user_agent="ua", retries=2)
    api._attempt = refuse
    try:
        asyncio.run(api.entries())
    except rss.RedditError as exc:
        gave_up.append(exc)
    assert gave_up[0].retry_after == 600.0, "the error that ends the retries still names the wait"


def test_a_report_the_server_will_not_take_still_arrives_as_text():
    """The rich report falls back to text, and the text path is HTML: a footer
    saying "/stats <ключ>" came back "can't parse entities", so nothing arrived."""
    import types as _types

    from aiogram.exceptions import TelegramBadRequest

    sent = []

    async def refuse(*a, **kw):
        raise TelegramBadRequest(method=None, message="unknown method")

    async def keep(chat_id, thread_id, text, markup=None):
        sent.append(text)
        return object()

    blocks = bot.render_platform_stats("reddit", "A & B", {"reddit:x": {"seen": 1}}, {}, {}, {})
    saved_bot, saved_send = bot.bot, bot._send
    bot.bot, bot._send = _types.SimpleNamespace(send_rich_message=refuse), keep
    try:
        asyncio.run(bot._send_rich(7, 0, blocks))
    finally:
        bot.bot, bot._send = saved_bot, saved_send
    assert "&lt;ключ&gt;" in sent[0] and "A &amp; B" in sent[0], sent
    assert "<ключ>" not in sent[0]

    # A full list of subreddits is well past one message: paged, not clipped, so
    # the line under the table — with the lost posts in it — still arrives.
    sent.clear()
    big = bot.render_platform_stats(
        "reddit", "Итоги",
        {f"reddit:sub{i}": {"seen": i + 1} for i in range(reddit.MAX_SUBS)},
        {"poll": 3, "gap": 1}, {}, {},
    )
    bot.bot, bot._send = _types.SimpleNamespace(send_rich_message=refuse), keep
    try:
        asyncio.run(bot._send_rich(7, 0, big))
    finally:
        bot.bot, bot._send = saved_bot, saved_send
    assert len(sent) > 1 and all(len(page) <= 4096 for page in sent), [len(p) for p in sent]
    everything = "\n".join(sent)
    assert all(f"reddit:sub{i}" in everything for i in range(reddit.MAX_SUBS))
    assert "посты потеряны · 1" in everything and "Один источник целиком" in sent[-1]

    # Rich HTML falls back the same way. Its lines come from the tags — a
    # newline is a space there — and every tag goes, entities and all.
    sent.clear()
    bot.bot, bot._send = _types.SimpleNamespace(send_rich_message=refuse), keep
    try:
        asyncio.run(bot._send_rich(7, 0, "<h3>A &amp; B</h3><ul><li>один</li><li><b>два</b><br>"
                                         "<code>x:1</code></li></ul><footer>/unblock &lt;ключ&gt;"
                                         "</footer>"))
    finally:
        bot.bot, bot._send = saved_bot, saved_send
    assert sent == ["A &amp; B\n• один\n• два\nx:1\n\n/unblock &lt;ключ&gt;"], sent
    assert bot._flat("<table><tr><th>a</th><th>b</th></tr><tr><td>1</td><td>2</td></tr></table>"
                     ) == "a · b\n1 · 2", "cells joined between, not after the last"


def test_router_sends_each_argument_to_its_own_source():
    """/add r/forhire used to reach the Telegram reader and come back "not
    found". The argument decides which source it is for."""
    class Chats:
        name = "telegram"

        def __init__(self):
            self.tried = Counter()

        async def add(self, ref):
            self.tried[ref] += 1
            if ref == "@boom":
                raise RuntimeError("boom")
            if ref.startswith("@down") or ref == "@flaky" and self.tried[ref] < 3:
                return registry.Later(f"later:{ref}")
            return f"tg:{ref}"

        async def drop(self, ref):
            return f"tg-:{ref}"

    class Mailbox:
        name = "mail"  # no add/drop at all: its forums are code

    subs, chats = reddit.RedditSource(), Chats()
    everything = [chats, subs, Mailbox()]
    for ref in ("r/forhire", "/r/forhire", "R/ForHire", "reddit:forhire",
                "https://old.reddit.com/r/forhire/", "www.reddit.com/r/forhire"):
        assert registry.owner(everything, ref) is subs, ref
    for ref in ("@forhire", "forhire", "t.me/+abcdef", "-1001234567890", "Фриланс / заказы",
                "r/forhire jobs mirror", "Reddit: вакансии"):
        assert registry.owner(everything, ref) is chats, ref
    assert registry.owner([subs], "@chat") is None, "nobody takes what is not theirs"
    assert "Не понимаю" in asyncio.run(registry.manage([subs], "add", "@chat"))
    assert asyncio.run(registry.manage(everything, "drop", "@chat")) == "tg-:@chat"

    saved, gap, retry_gap = bot.add_source, bot.ADD_GAP, bot.ADD_RETRY_GAP
    bot.add_source = functools.partial(registry.manage, everything, "add")
    bot.ADD_RETRY_GAP = 0
    try:
        m = Msg()
        asyncio.run(bot.cmd_add(m, args("@some_chat")))
        assert m.replies == ["tg:@some_chat"]
        usage = Msg()
        asyncio.run(bot.cmd_add(usage, args("")))
        assert "r/forhire" in usage.replies[0] and ".env" in usage.replies[0], \
            "the usage names both kinds, and says why forums are not one of them"
        blank = Msg()
        asyncio.run(bot.cmd_add(blank, args(" ,\n ")))
        assert "Использование" in blank.replies[0], "separators alone are no reference"

        # Fifteen chats used to be fifteen commands. A pasted list is one, and
        # a reference that blows up does not lose the answers for the others.
        bot.ADD_GAP = 0
        batch = Msg()
        asyncio.run(bot.cmd_add(batch, args("@a, @boom\n@a  t.me/b,\n")))
        assert len(batch.replies) == 2, "one note that it started, one report"
        report = batch.replies[1]
        assert report.count("tg:@a") == 1, "a repeated reference is added once"
        assert "ошибка: RuntimeError" in report and "tg:t.me/b" in report
        assert report.index("tg:@a") < report.index("RuntimeError") < report.index("tg:t.me/b")
        assert chats.tried["@boom"] == 1, "a crash is not a «not now»: it is not asked again"

        # Half of a pasted list of subreddits used to come back as a 429 to be
        # re-typed by hand. "Not now" is asked again; the error is what is left.
        retried = Msg()
        asyncio.run(bot.cmd_add(retried, args("@flaky @down @down2 @b @down3")))
        report = retried.replies[1]
        assert "tg:@flaky" in report and chats.tried["@flaky"] == 3, report
        assert f"later:@down Попыток: {bot.ADD_TRIES} за" in report, report
        assert chats.tried["@down"] == chats.tried["@down3"] == bot.ADD_TRIES
        assert chats.tried["@down2"] == 1 and "later:@down2\n" in report, \
            "after a reference used up its tries the next gets one, until one goes through"
        single = Msg()
        asyncio.run(bot.cmd_add(single, args("@down4")))
        assert len(single.replies) == 2 and "повторю сам" in single.replies[0], \
            "a single /add that has to wait says so rather than going quiet for minutes"
        assert single.replies[1].startswith(f"later:@down4 Попыток: {bot.ADD_TRIES}")

        # A hundred subreddits take hours: the report comes ten at a time, and
        # a part of it that cannot be sent costs none of the references after.
        class Refusing(Msg):
            async def answer(self, text, **kw):
                if "@c10<" in text:
                    raise RuntimeError("telegram is having a moment")
                await super().answer(text, **kw)

        many = Refusing()
        refs = [f"@c{i}" for i in range(21)]
        asyncio.run(bot.cmd_add(many, args(" ".join(refs))))
        parts = many.replies[1:]
        assert len(parts) == 2, parts
        assert "tg:@c9" in parts[0] and "@c10<" not in parts[0], parts[0]
        assert "tg:@c20" in parts[1], "the references after a refused part are still added"
        assert all(chats.tried[ref] == 1 for ref in refs)
    finally:
        bot.add_source, bot.ADD_GAP, bot.ADD_RETRY_GAP = saved, gap, retry_gap


def test_add_asks_reddit_again_but_never_inside_a_wait_it_named():
    """Reddit's throttle refused every other check of a pasted list, and each
    refusal was an /add to type again. A 429 is asked about again after a
    pause; a wait Reddit named that no retry can sit out is not knocked on."""
    import types as _types
    source = reddit.RedditSource()
    throttled = rss.RedditError("HTTP 429: slow down", kind="429", status=429)
    newest = dict(rss.parse(FEED)[0], created_utc=iso(time.time() - 60))
    slept = []

    async def sleep(seconds):
        slept.append(seconds)

    saved = bot.add_source, bot.asyncio
    bot.add_source, bot.asyncio = source.add, _types.SimpleNamespace(sleep=sleep)
    try:
        with subreddits(), probing((throttled, [newest])) as made:
            answer = asyncio.run(bot._add_patiently("r/retrysub", bot.ADD_TRIES))
        assert answer.startswith("Добавлен r/retrysub"), answer
        assert len(requested(made)) == 2 and slept == [bot.ADD_RETRY_GAP]

        slept.clear()
        with subreddits(), probing(throttled) as made:
            answer = asyncio.run(bot._add_patiently("r/retrysub", bot.ADD_TRIES))
        assert isinstance(answer, registry.Later) and f"Попыток: {bot.ADD_TRIES}" in answer
        assert len(requested(made)) == bot.ADD_TRIES, answer
        assert slept == [bot.ADD_RETRY_GAP * n for n in range(1, bot.ADD_TRIES)], \
            "the pause grows, and nothing is slept after the last try"

        slept.clear()
        banned = rss.RedditError("giving up after 1 attempts: HTTP 429", kind="429")
        banned.retry_after = 600.0
        bot.add_source = reddit.RedditSource().add
        with subreddits(), probing(banned) as made:
            answer = asyncio.run(bot._add_patiently("r/retrysub", bot.ADD_TRIES))
        assert answer.wait == 600.0, "the wait Reddit named travels with the answer"
        assert len(requested(made)) == 1 and slept == [], \
            "ten minutes outlast every retry: one request, and the answer at once"
        assert "Попыток" not in answer, "nor does it claim tries it did not make"
        assert reddit_store.subreddits() == {}
    finally:
        bot.add_source, bot.asyncio = saved


def test_reddit_skips_what_was_written_before_anyone_asked_for_it():
    """Telegram starts a new chat at its latest message. A subreddit has no
    cursor: a quiet one's listing reaches months back, and without a floor the
    first poll after /add was a hundred stale orders, every one of them billed."""
    now = time.time()

    def row(i, sub, age):
        return {"id": f"t3_fl{i}", "title": f"[Hiring] floor test {i}", "body": "x",
                "subreddit": sub, "permalink": f"/r/{sub}/comments/fl{i}/x/",
                "created_utc": iso(now - age) if age is not None else ""}

    rows = [
        row(1, "newsub", 3600),                   # before /add
        row(2, "newsub", 60),                     # after it
        row(3, "oldsub", reddit.MAX_AGE + 3600),  # past what a claim outlives
        row(4, "oldsub", 3600),
        row(5, "oldsub", None),                   # undated: kept, not guessed at
    ]
    source = reddit.RedditSource()
    today = store.day()
    stale = lambda: store.platform_stats(today, today).get("reddit", {}).get("stale", 0)  # noqa: E731
    before = stale()
    with subreddits("oldsub"):
        reddit_store.add("newsub", int(now - 600))
        asyncio.run(source._poll(FakeFeed(rows), pipeline.sink))
        assert [p.external_id for p in drain()] == ["fl2", "fl4", "fl5"]
        assert stale() - before == 2
        asyncio.run(source._poll(FakeFeed(rows), pipeline.sink))
        assert stale() - before == 2, "a post that stays in the listing is skipped once, not per poll"

    saved = reddit.MAX_AGE
    for bad in (store.CLAIM_KEEP, int(reddit.INTERVAL)):
        reddit.MAX_AGE = bad
        try:
            reddit.RedditSource().validate()
        except SystemExit:
            pass
        else:
            raise AssertionError(f"REDDIT_MAX_AGE={bad} would read a post twice or never")
        finally:
            reddit.MAX_AGE = saved


def page_rows(now, prefix, n, age, sub="pagesub", step=1):
    """`n` entries of `sub`, newest first, the first written `age` seconds
    before `now` and each one `step` seconds before the one above it."""
    return [{"id": f"t3_{prefix}{i}", "title": f"[Hiring] {prefix} {i}", "body": "x",
             "subreddit": sub, "permalink": f"/r/{sub}/comments/{prefix}{i}/x/",
             "created_utc": iso(now - age - i * step)} for i in range(n)]


def _when_text(at):
    return reddit._when(at)


def ids_of(rows):
    return sorted(row["id"][3:] for row in rows)


def taken():
    return sorted(p.external_id for p in drain())


class Flaky(FakeFeed):
    """Page one and nothing after it: every turned page is a 429."""

    async def entries(self, after=""):
        if after:
            raise rss.RedditError("giving up after 1 attempts: HTTP 429", kind="429")
        return await super().entries(after)


@contextlib.contextmanager
def reddit_alerts():
    alerts = []

    async def catch(text):
        alerts.append(text)

    saved_mark, saved_alert = reddit_store.covered(), notify.alert
    notify.alert = catch
    try:
        yield alerts
    finally:
        notify.alert = saved_alert
        store.conn().execute("DELETE FROM reddit_read")
        store.conn().commit()
        if saved_mark is not None:
            reddit_store.cover(saved_mark)
        drain()


def test_reddit_reads_back_to_the_last_poll_however_many_pages_it_takes():
    """A page is a hundred entries, and two hundred subreddits write more than
    that between two polls after a restart or a run of 429s. What fell off the
    end of the page used to be lost without a word. Now a poll turns pages until
    it is back among what the last complete one read — ten covered entries in a
    row, not one out of place — a poll that fails half-way leaves that for the
    next one, and Reddit's own floor is the only loss, said out loud."""
    now = time.time()
    today = store.day()
    before = store.platform_stats(today, today).get("reddit", {})
    source = reddit.RedditSource()
    with subreddits("pagesub"), reddit_alerts() as alerts:
        # The last complete poll began fifty minutes ago, and read all of this.
        reddit_store.cover(int(now - 3000))
        read = page_rows(now, "old", 150, 3000 + reddit.SLACK)
        # Out of place, hours old: seven read long ago at the top of the page,
        # nine more at its end — one short of OVERLAP — and ten in between that
        # nobody has read: new to the ledger however old they are, so no part of
        # a run. None of it is the mark.
        top = page_rows(now, "top", 7, 6 * 3600)
        stray = page_rows(now, "stray", 9, 5 * 3600)
        for row in read + top + stray:
            store.claim("reddit:pagesub", row["id"][3:])
        odd = page_rows(now, "odd", 10, 4 * 3600)
        new = page_rows(now, "new", 250, 60)
        listing = top + new[:74] + odd + stray + new[74:] + read
        feed = FakeFeed(listing, {"429": 1})
        asyncio.run(source._poll(feed, pipeline.sink))
        assert feed.after == ["", "t3_stray8", "t3_new173"], feed.after
        assert taken() == ids_of(odd + new), "every one of them, and not one read before"
        assert reddit_store.covered() >= int(now), "and the mark moves to this poll"

        mark = int(now) - 1
        reddit_store.cover(mark)
        beat = registry._state("reddit")["last_ok"]
        more = page_rows(now, "more", 150, 30)
        asyncio.run(source._poll(Flaky(more + listing), pipeline.sink))
        assert taken() == ids_of(more[:100]) and reddit_store.covered() == mark, \
            "a page that failed every try leaves the mark where it was"
        assert registry._state("reddit")["last_ok"] == beat, \
            "and a poll that never got back to the mark is no sign of life"
        asyncio.run(source._poll(FakeFeed(more + listing), pipeline.sink))
        assert taken() == ids_of(more[100:]), \
            "so the next poll reads the rest of that stretch, and only the rest"
        assert registry._state("reddit")["last_ok"] > beat

        class Filtered(FakeFeed):
            """Three entries short of a full first page, and more below it."""

            async def entries(self, after=""):
                page = await super().entries(after)
                return page if after else page[3:]

        lean = page_rows(now, "lean", 150, 20)
        asyncio.run(source._poll(Filtered(lean + more + listing), pipeline.sink))
        assert taken() == ids_of(lean[3:]), "a short page is no end of the listing"
        assert not alerts, alerts

        # Two hours unread, and the listing ends 250 entries in: too soon for
        # Reddit's floor. Reddit having a moment, so nothing is written off.
        mark = int(now - 7200)
        reddit_store.cover(mark)
        asyncio.run(source._poll(FakeFeed(page_rows(now, "early", 250, 1)), pipeline.sink))
        assert len(taken()) == 250 and reddit_store.covered() == mark, \
            "an end that soon leaves the mark where it was"
        assert not [a for a in alerts if "потеряна" in a], alerts
        # Six hundred in, it is the floor: a short page, then nothing past its
        # last entry or the two above it.
        flood = page_rows(now, "flood", 600, 1)
        feed = FakeFeed(flood)
        asyncio.run(source._poll(feed, pipeline.sink))
        assert len(taken()) == 600
        assert feed.after == ["", *(f"t3_flood{i * 100 + 99}" for i in range(6)),
                              "t3_flood598", "t3_flood597"], feed.after
        lost = [a for a in alerts if "потеряна" in a]
        assert len(lost) == 1 and "всё, что отдаёт Reddit — 6 стр., 600 постов" in lost[0], alerts
        assert _when_text(mark - reddit.SLACK) in lost[0], "with the times to read by hand"
        assert any("не дочитывается" in a for a in alerts), "two hours still: said first"
        assert "снова дочитан" in alerts[-1], alerts
        assert reddit_store.covered() >= int(now), "past the floor there is nothing to wait for"
        vitals = source.vitals()

        asyncio.run(source._poll(FakeFeed(page_rows(now, "calm", 3, 1)), pipeline.sink))
        assert len(taken()) == 3, "a listing shorter than a page is all there is"
        assert len(alerts) == 3, "and no loss in it"
        asyncio.run(source._poll(FakeFeed(rss.RedditError("x", kind="5xx"), {"5xx": 3}),
                                 pipeline.sink))
        listed = source.describe()

    after = store.platform_stats(today, today)["reddit"]
    delta = {kind: n - before.get(kind, 0) for kind, n in after.items()}
    assert (delta["poll"], delta["poll_fail"]) == (8, 3), delta
    assert delta["err:429"] == 1 and delta["err:5xx"] == 3, \
        "every failed attempt, retries included, by what went wrong"
    assert delta["fresh"] == 260 + 100 + 50 + 147 + 250 + 600 + 3 and delta["gap"] == 1
    assert vitals[0] == "⚠️ разрывов, посты потеряны: 1", "a loss is the first line"
    assert vitals[1].startswith("⚠️ неудачных опросов:") and "429×" in vitals[1], vitals
    assert any("прочитано всё" in line for line in vitals), vitals
    assert "последний пост" in listed[0], listed
    assert "reddit" not in store.stats_between(today, today), "none of it is a feed's traffic"


def test_reddit_tells_the_end_of_the_listing_from_reddit_misbehaving():
    """Every answer that would have ended a poll on a wrong guess: an entry
    removed between two pages, a page that was not turned, a page that is the
    same as the one before, a fatal half-way, a reader down for longer than
    REDDIT_MAX_AGE, and a first poll on a database that has claims but no mark."""
    now = time.time()
    new = page_rows(now, "gone", 250, 60)
    # What the last complete poll, ten minutes ago, had read.
    base = page_rows(now, "base", 20, 1000)
    for row in base:
        store.claim("reddit:pagesub", row["id"][3:])

    class Vanishing(FakeFeed):
        """Removes the last entry of every page it serves before the next one."""

        async def entries(self, after=""):
            page = await super().entries(after)
            if page and len(page) == reddit.LIMIT:
                self.outcome = [row for row in self.outcome if row is not page[-1]]
            return page

    class Unturned(FakeFeed):
        async def entries(self, after=""):
            return await super().entries("")

    source = reddit.RedditSource()
    with subreddits("pagesub"), reddit_alerts() as alerts:
        reddit_store.cover(int(now - 600))
        feed = Vanishing(new + base)
        asyncio.run(source._poll(feed, pipeline.sink))
        assert taken() == ids_of(new), "the entry asked after was gone; the one above it was not"
        assert feed.after[:3] == ["", "t3_gone99", "t3_gone98"], feed.after
        assert reddit_store.covered() >= int(now) and not alerts, alerts

        mark = int(now) - 1
        reddit_store.cover(mark)
        asyncio.run(source._poll(Unturned(page_rows(now, "same", 150, 60) + base),
                                 pipeline.sink))
        assert len(taken()) == 100 and reddit_store.covered() == mark, \
            "a page that was not turned is no end of anything"

        class Fatal(FakeFeed):
            async def entries(self, after=""):
                if after:
                    raise rss.RedditFatal("HTTP 404", status=404)
                return await super().entries(after)

        today = store.day()
        fresh = store.platform_stats(today, today)["reddit"].get("fresh", 0)
        try:
            asyncio.run(source._poll(Fatal(page_rows(now, "fatal", 150, 60) + base),
                                     pipeline.sink))
        except rss.RedditFatal:
            pass
        else:
            raise AssertionError("a fatal still reaches the supervisor")
        assert store.platform_stats(today, today)["reddit"]["fresh"] - fresh == 100, \
            "and the page it delivered before that is counted"
        assert len(taken()) == 100 and reddit_store.covered() == mark

        # Not turned once, with a post that came in since on top of page one:
        # taken at its word, the newcomer would be the next page and the listing
        # would seem to end under it. Asked again, the page turns.
        turn = page_rows(now, "turn", 250, 60)
        arrival = page_rows(now, "arrival", 1, 30)[0]

        class TurnsLate(FakeFeed):
            async def entries(self, after=""):
                if after and arrival not in self.outcome:
                    self.outcome = [arrival, *self.outcome]
                    after = ""
                return await super().entries(after)

        asyncio.run(source._poll(TurnsLate(turn + base), pipeline.sink))
        assert taken() == ids_of(turn) and reddit_store.covered() >= int(now), \
            "a page that was not turned once is asked for again"

        # Down four days: what was written since the mark and is past
        # REDDIT_MAX_AGE now is skipped by design, and is lost all the same.
        # What a subreddit added since wrote before it was added is no loss.
        reddit_store.cover(int(now - 4 * 86400))
        reddit_store.add("latesub", int(now - 86400))
        aged = page_rows(now, "aged", 30, reddit.MAX_AGE + 3600)
        prior = page_rows(now, "prior", 5, 2 * 86400, sub="latesub")
        asyncio.run(source._poll(FakeFeed(page_rows(now, "young", 20, 60) + prior + aged),
                                 pipeline.sink))
        assert len(taken()) == 20
        lost = [a for a in alerts if "потеряна" in a]
        assert len(lost) == 1 and "30 постов" in lost[0] and "REDDIT_MAX_AGE" in lost[0], alerts

        # An alert that never goes out costs the poll nothing: the mark moves
        # before it, and the poll stops waiting for it after ALERT_TIMEOUT.
        async def hang(text):
            await asyncio.sleep(3600)

        saved = notify.alert, reddit.ALERT_TIMEOUT
        notify.alert, reddit.ALERT_TIMEOUT = hang, 0.05
        try:
            reddit_store.cover(int(now - 4 * 86400))
            asyncio.run(asyncio.wait_for(
                source._poll(FakeFeed(page_rows(now, "young", 20, 60) + aged), pipeline.sink), 5))
        finally:
            notify.alert, reddit.ALERT_TIMEOUT = saved
        assert reddit_store.covered() >= int(now)

    # Pages of one poll keep REQUEST_GAP between them like any two requests.
    stamps = []

    class Clocked(FakeFeed):
        async def entries(self, after=""):
            stamps.append(asyncio.get_running_loop().time())
            return await super().entries(after)

    saved_gap, reddit.REQUEST_GAP = reddit.REQUEST_GAP, 0.05
    try:
        with subreddits("pagesub"), reddit_alerts():
            reddit_store.cover(int(now - 600))
            asyncio.run(reddit.RedditSource()._poll(
                Clocked(page_rows(now, "spaced", 150, 60) + base),
                pipeline.sink))
    finally:
        reddit.REQUEST_GAP = saved_gap
    assert len(stamps) == 2 and stamps[1] - stamps[0] >= 0.05, stamps

    # A database with claims and no mark: the version before this one read up
    # to its last claim. A first poll that fails half-way must not leave the
    # next one its own claims to stop on.
    import tempfile

    with tempfile.TemporaryDirectory() as tmp, other_database(f"{tmp}/seed.db"):
        reddit_store.install()
        reddit_store.add("seedsub", 0)
        then = int(now - 1800)
        read = page_rows(now, "seen", 50, 1800 + reddit.SLACK, sub="seedsub")
        for row in read:
            store.claim("reddit:seedsub", row["id"][3:])
        store.conn().execute("UPDATE seen SET at = ?", (then,))
        store.conn().commit()
        unread = page_rows(now, "unread", 150, 60, sub="seedsub")
        # Two hours since the last claim of the version before: no poll of this
        # one has failed, and the first one says nothing about it.
        quiet = reddit.RedditSource()
        deep = page_rows(now, "deep", 20, 9000, sub="seedsub")
        for row in deep:
            store.claim("reddit:seedsub", row["id"][3:])
        with reddit_alerts() as alerts:
            store.conn().execute("UPDATE seen SET at = ?", (int(now - 7200),))
            asyncio.run(quiet._poll(FakeFeed(page_rows(now, "q", 5, 60, sub="seedsub") + deep),
                                    pipeline.sink))
            assert reddit_store.covered() >= int(now) and not alerts, alerts
        store.conn().execute("UPDATE seen SET at = ?", (then,))
        store.conn().commit()
        seeded = reddit.RedditSource()
        asyncio.run(seeded._poll(Flaky(unread + read), pipeline.sink))
        assert reddit_store.covered() == then, "the mark is the last claim, and stays there"
        asyncio.run(seeded._poll(FakeFeed(unread + read), pipeline.sink))
        assert taken() == ids_of(unread), "and the next poll reads past its own claims"
        assert reddit_store.covered() >= int(now)


def test_reddit_moves_the_mark_only_on_an_answer_it_can_trust():
    """The second round of answers a poll used to take at its word: the end of
    the listing one page in, a listing of somebody else's subreddits, a stale
    copy of it, a page with nothing datable on it, a mark ahead of the clock, a
    wait Reddit named that outlasts the interval — and the answers that are
    fine after all: a listing that ends just past the mark, a page that fails
    once."""
    now = time.time()
    base = page_rows(now, "base", 20, 1000)
    for row in base:
        store.claim("reddit:pagesub", row["id"][3:])
    today = store.day()

    def fails():
        return store.platform_stats(today, today).get("reddit", {}).get("poll_fail", 0)

    class Dry(FakeFeed):
        """Page one, and nothing after any entry of it: Reddit having a moment."""

        async def entries(self, after=""):
            if after:
                self.after.append(after)
                return []
            return await super().entries(after)

    class Hiccup(FakeFeed):
        """Every page after the first fails once, and is there when asked again."""

        async def entries(self, after=""):
            if after and after not in self.after:
                self.after.append(after)
                raise rss.RedditError("HTTP 503", kind="5xx", status=503)
            return await super().entries(after)

    source = reddit.RedditSource()
    with subreddits("pagesub"), reddit_alerts() as alerts:
        mark = int(now - 1800)
        reddit_store.cover(mark)
        before = fails()
        dry = Dry(page_rows(now, "dry", 150, 60) + base)
        asyncio.run(source._poll(dry, pipeline.sink))
        assert len(taken()) == 100 and reddit_store.covered() == mark, \
            "a full page and then nothing is no end of anything"
        assert dry.after == ["", "t3_dry99", "t3_dry98", "t3_dry97"], dry.after
        assert fails() - before == 1 and not alerts, alerts
        asyncio.run(source._poll(FakeFeed(page_rows(now, "dry", 150, 60) + base), pipeline.sink))
        assert len(taken()) == 50, "and the next poll reads the rest"

        # Ends four entries past the mark: back among what was read.
        reddit_store.cover(int(now - 600))
        asyncio.run(source._poll(FakeFeed(page_rows(now, "shallow", 120, 60) + base[:4]),
                                 pipeline.sink))
        assert len(taken()) == 120 and reddit_store.covered() >= int(now) and not alerts

        hiccup = Hiccup(page_rows(now, "hic", 350, 60) + base)
        reddit_store.cover(int(now - 600))
        asyncio.run(source._poll(hiccup, pipeline.sink))
        assert len(taken()) == 350 and reddit_store.covered() >= int(now), \
            "a page that fails once is asked again, in its turn, and so is every next one"

        mark = int(now) - 1
        reddit_store.cover(mark)
        before = fails()
        alien = page_rows(now, "alien", 30, 60, sub="askreddit")
        asyncio.run(source._poll(FakeFeed(alien + page_rows(now, "own", 5, 60) + base),
                                 pipeline.sink))
        assert taken() == ids_of(page_rows(now, "own", 5, 60)), \
            "somebody else's listing is read by nobody"
        assert reddit_store.covered() == mark and fails() - before == 1

        source._top = int(now - 60)
        asyncio.run(source._poll(FakeFeed(base), pipeline.sink))
        assert reddit_store.covered() == mark, "a copy of the listing stuck in a cache"
        source._top = None

        undated = [dict(row, created_utc="") for row in page_rows(now, "nodate", 5, 60)]
        asyncio.run(source._poll(FakeFeed(undated), pipeline.sink))
        assert len(taken()) == 5 and reddit_store.covered() == mark, \
            "read, since they may be orders, but no sign of where the mark is"

        # Ahead of the clock: every claim would pass for covered, this poll's own
        # included. It reads on past them, and puts the mark back on the clock.
        reddit_store.cover(int(now + 3600))
        ahead = page_rows(now, "ahead", 150, 60)
        asyncio.run(source._poll(Flaky(ahead + base), pipeline.sink))
        asyncio.run(source._poll(FakeFeed(ahead + base), pipeline.sink))
        assert len(taken()) == 150 and int(now) <= reddit_store.covered() <= time.time()
        assert not [a for a in alerts if "потеряна" in a], alerts

        # Stuck for two hours across two polls: said once.
        reddit_store.cover(int(now - 7200))
        stuck = page_rows(now, "stuck", 150, 60)
        asyncio.run(source._poll(Flaky(stuck + base), pipeline.sink))
        asyncio.run(source._poll(Flaky(stuck + base), pipeline.sink))
        assert sum("не дочитывается" in a for a in alerts) == 1, alerts
        drain()

        # A wait Reddit named that outlasts the interval fails the poll at once,
        # rather than sleep through the hour the mark is watched for.
        mark = reddit_store.covered()
        source._not_before = time.monotonic() + 10_000
        started = time.monotonic()
        asyncio.run(source._poll(FakeFeed(base), pipeline.sink))
        assert time.monotonic() - started < 5 and reddit_store.covered() == mark
        held = reddit.RedditSource()
        held._not_before = source._not_before

        async def probe_behind_a_poll():
            await held._lock.acquire()  # a poll in the middle of its request
            try:
                return await held.add("r/heldsub")
            finally:
                held._lock.release()

        answer = asyncio.run(asyncio.wait_for(probe_behind_a_poll(), 5))
        assert isinstance(answer, registry.Later) and "не беспокоить" in answer, \
            "and a check names the wait at once instead of queueing behind it"

        # Nothing to read is everything read: a list emptied for a week and
        # filled again owes nothing for that week.
        reddit_store.cover(int(now - 7 * 86400))
        with subreddits():
            asyncio.run(source._poll(FakeFeed(base), pipeline.sink))
        assert reddit_store.covered() >= int(now), "an empty list is all of it read"


def test_reddit_sweeps_below_where_polls_stop_once_an_hour():
    """A post that turns up in the listing below where polls stop — approved by
    a moderator hours after it was written, or from a subreddit the merged
    listing left out for a while — is never reached by a poll that stops at the
    mark. Once an hour a poll reads on to the end of what Reddit serves."""
    now = time.time()
    fresh = page_rows(now, "swnew", 30, 60)
    older = page_rows(now, "swold", 300, 1200)
    for row in older:
        store.claim("reddit:pagesub", row["id"][3:])
    late = page_rows(now, "swlate", 1, 3 * 3600)
    listing = fresh + older + late
    today = store.day()
    found = store.platform_stats(today, today).get("reddit", {}).get("late", 0)
    with subreddits("pagesub"), reddit_alerts() as alerts:
        source = reddit.RedditSource()
        reddit_store.cover(int(now - 600))
        feed = FakeFeed(listing)
        asyncio.run(source._poll(feed, pipeline.sink))
        assert taken() == ids_of(fresh) and feed.after == [""], "a poll stops at the mark"
        source._swept_at -= reddit.SWEEP_EVERY
        due = source._swept_at
        # Failing below the mark, a sweep has still read all above it; it is just
        # not done, and the next poll sweeps again.
        reddit_store.cover(int(now - 600))
        asyncio.run(source._poll(Flaky(listing), pipeline.sink))
        assert reddit_store.covered() >= int(now) and source._swept_at == due
        feed = FakeFeed(listing)
        asyncio.run(source._poll(feed, pipeline.sink))
        assert taken() == ids_of(late), "the sweep an hour on reads down and finds it"
        assert len(feed.after) > 4 and not alerts, (feed.after, alerts)
        assert source._swept_at >= now, "and the next one is an hour from now"
    assert store.platform_stats(today, today)["reddit"]["late"] - found == 1


def test_reddit_sweeps_twelve_pages_but_catches_up_a_day():
    """At 300 subreddits the 1200 entries a poll read at most are 7–13h of the
    listing, so an outage that long lost posts Reddit was still serving. A poll
    now reads down to the mark as far as CATCHUP_ENTRIES, while past the mark
    the hourly sweep still reads SWEEP_ENTRIES in all. The pace a read that deep
    saw turns both into hours, for /status and for the stale-mark alert."""
    now = time.time()
    base = page_rows(now, "cubase", 20, 20 * 3600)
    for row in base:
        store.claim("reddit:pagesub", row["id"][3:])
    today = store.day()
    gaps = store.platform_stats(today, today).get("reddit", {}).get("gap", 0)
    with subreddits("pagesub"), reddit_alerts() as alerts:
        # An outage of nineteen hours: 2500 posts since, one every 25 seconds.
        cold = reddit.RedditSource()
        reddit_store.cover(int(now - 19 * 3600))
        asyncio.run(cold._poll(Flaky(page_rows(now, "cuflaky", 150, 60) + base),
                               pipeline.sink))
        stuck = [a for a in alerts if "не дочитывается" in a]
        assert len(stuck) == 1 and "уложится в 3000 постов ленты" in stuck[0], \
            "before any deep read the alert says it in entries"
        assert not any(line.startswith("вглубь") for line in cold.vitals())
        drain()

        source = reddit.RedditSource()
        new = page_rows(now, "cunew", 2500, 60, step=25)
        feed = FakeFeed(new + base)
        asyncio.run(source._poll(feed, pipeline.sink))
        assert taken() == ids_of(new) and len(feed.after) == 26, len(feed.after)
        assert reddit_store.covered() >= int(now), "back to the mark, 26 pages down"
        assert not [a for a in alerts if "потеряна" in a], alerts
        # 2520 entries over twenty hours: 126 an hour, so twelve pages are ~9h
        # and a catch-up ~23h.
        assert round(source._pace * 3600) == 126, source._pace * 3600
        depth = next(line for line in source.vitals() if line.startswith("вглубь"))
        assert "часовой проход ~9ч" in depth and "догонка после простоя ~23ч" in depth, depth
        assert "~126 постов в час" in depth, depth

        # A poll that fails two pages in, over a quiet stretch, is no pace.
        # And with one, the alert says by when the catch-up has to start.
        mark = int(now - 2 * 3600)
        reddit_store.cover(mark)
        asyncio.run(source._poll(Flaky(page_rows(now, "cuquiet", 300, 60, step=60) + base),
                                 pipeline.sink))
        assert round(source._pace * 3600) == 126, source._pace * 3600
        reach = source._reach(reddit.CATCHUP_ENTRIES)
        deadline = mark - reddit.SLACK - reddit.OVERLAP / source._pace + reach
        stuck = [a for a in alerts if "не дочитывается" in a]
        assert f"если начнётся до {_when_text(deadline)}" in stuck[-1], stuck[-1]
        assert "~23ч при нынешних ~126 постах в час" in stuck[-1], stuck[-1]
        drain()

        # Two days down and a flood since: it stops at CATCHUP_ENTRIES and says
        # what it could not read, with the times.
        reddit_store.cover(int(now - 2 * 86400))
        flood = page_rows(now, "cuflood", 3200, 30, step=10)
        feed = FakeFeed(flood)
        asyncio.run(source._poll(feed, pipeline.sink))
        assert taken() == ids_of(flood[:reddit.CATCHUP_ENTRIES]) and len(feed.after) == 30
        lost = [a for a in alerts if "потеряна" in a]
        assert len(lost) == 1 and "до предела догонки после простоя — 30 стр., 3000 постов" \
            in lost[0], lost
        stuck = [a for a in alerts if "не дочитывается" in a]
        assert "уже не дочитать: опрос, начатый сейчас, дойдёт только до" in stuck[-1] \
            and "~23ч при нынешних ~126 постах в час" in stuck[-1], \
            "two days down is past the deadline, and it says so"
        assert reddit_store.covered() >= int(now), "nothing deeper is coming"

        # Past a mark ten minutes old the sweep reads twelve pages and stops,
        # with nothing lost: the ones below were read an hour ago.
        reddit_store.cover(int(now - 600))
        fresh = page_rows(now, "cusw", 30, 60)
        older = page_rows(now, "cuold", 2000, 1200)
        for row in older:
            store.claim("reddit:pagesub", row["id"][3:])
        source._swept_at -= reddit.SWEEP_EVERY
        feed = FakeFeed(fresh + older)
        asyncio.run(source._poll(feed, pipeline.sink))
        assert taken() == ids_of(fresh) and len(feed.after) == 12, len(feed.after)
        assert source._swept_at >= now and len(lost) == 1
    assert store.platform_stats(today, today)["reddit"]["gap"] - gaps == 1


def test_reddit_reads_the_job_subreddits_a_day_deep_on_their_own():
    """A moderator approves a post on r/ProgrammingJobs hours after it was
    written, and the merged listing files it under when it was written: below
    where polls stop, and at 300 subreddits below where the sweep stops as well.
    Once an hour the narrow feed reads the job subreddits alone, a day back. It
    is a safety net: no mark, no alert, and a pass that fails costs nothing."""
    now = time.time()
    today = store.day()

    def ops():
        return store.platform_stats(today, today).get("reddit", {})

    before = ops()
    # Newest first, as the listing serves them: one post minutes old, 150 that
    # the merged listing read over the last twelve hours, two approved fifteen
    # hours after they were written and read by nobody, and a day and more back
    # what was read then.
    early = page_rows(now, "jbearly", 1, 30, sub="forhire")
    read = page_rows(now, "jbread", 150, 120, sub="forhire", step=300)
    late = page_rows(now, "jblate", 2, 15 * 3600, sub="programmingjobs")
    older = page_rows(now, "jbold", 100, 30 * 3600, sub="forhire", step=60)
    for row in read + older:
        store.claim(f"reddit:{row['subreddit']}", row["id"][3:])
    never = page_rows(now, "jbnever", 5, 40 * 3600, sub="programmingjobs")
    listing = early + read + late + older + never
    with subreddits("programmingjobs", "forhire", "askreddit"), reddit_alerts() as alerts:
        source = reddit.RedditSource()
        source._swept_at = now - reddit.SWEEP_EVERY / 2
        mark = int(now - 600)
        reddit_store.cover(mark)
        feed = FakeFeed(listing)
        asyncio.run(source._sweep_jobs(feed, pipeline.sink))
        assert feed.after == [], "half an hour after the start, not before"

        source._jobs_at -= reddit.SWEEP_EVERY
        asyncio.run(source._sweep_jobs(feed, pipeline.sink))
        assert set(feed.asked[0]) == {"forhire", "programmingjobs"}, feed.asked
        assert feed.after == ["", "t3_jbread98"], "a day down, ten in a row, and it stops"
        assert taken() == ids_of(early + late), "what the merged listing never read"
        assert reddit_store.covered() == mark, "and no mark moves"
        assert 23 * 3600 < source._jobs_reach < 31 * 3600, source._jobs_reach
        after = ops()
        assert after["jobs_late"] - before.get("jobs_late", 0) == 2, \
            "the two approved late, and not the one that is merely early"
        assert after["jobs_pass"] - before.get("jobs_pass", 0) == 1
        assert after["pages"] - before.get("pages", 0) == 2
        narrow = next(line for line in source.vitals() if line.startswith("узкая лента"))
        assert "сабреддитов 2" in narrow and "нашла сегодня" in narrow, narrow
        assert "последний проход" in narrow and "прочитал на" in narrow, narrow
        assert any("forhire, hiring или jobs" in line for line in source.legend())

        asyncio.run(source._sweep_jobs(FakeFeed(listing), pipeline.sink))
        assert not drain(), "an hour until the next pass"

        # Failures cost the pass and nothing else, and the next poll tries again:
        # a page that fails, somebody else's listing, a listing that is empty or
        # ends a page in, short of the depth, with nothing to say it is the end.
        due = source._jobs_at = source._jobs_at - reddit.SWEEP_EVERY
        short = page_rows(now, "jbshort", 100, 60, sub="forhire")
        for row in short:
            store.claim("reddit:forhire", row["id"][3:])
        for outcome in (rss.RedditError("HTTP 503", kind="5xx", status=503),
                        page_rows(now, "jbalien", 5, 60, sub="askreddit") + listing,
                        [], short):
            asyncio.run(source._sweep_jobs(FakeFeed(outcome), pipeline.sink))
        assert source._jobs_at == due and ops()["jobs_fail"] - before.get("jobs_fail", 0) == 4
        assert not drain() and reddit_store.covered() == mark
        # A refusal will not clear in five minutes: it waits the hour.
        asyncio.run(source._sweep_jobs(FakeFeed(rss.RedditFatal("HTTP 403")), pipeline.sink))
        assert source._jobs_at >= now and ops()["jobs_fail"] - before.get("jobs_fail", 0) == 5
        assert not alerts, "a safety net raises no alert"

        # Never on the heels of the merged listing's own sweep.
        source._jobs_at, source._swept_at = due, time.time()
        feed = FakeFeed(listing)
        asyncio.run(source._sweep_jobs(feed, pipeline.sink))
        assert feed.after == [], "a quarter of an hour after the sweep, not before"

        with patched(reddit, "JOBS_DEPTH", 0):
            feed = FakeFeed(listing)
            asyncio.run(source._sweep_jobs(feed, pipeline.sink))
            assert feed.after == [] and not any(
                line.startswith("узкая лента") for line in source.vitals()), "0 is off"
            assert len(source.legend()) == 1
        with subreddits("askreddit"):
            source._swept_at = now - reddit.SWEEP_EVERY / 2
            feed = FakeFeed(listing)
            asyncio.run(source._sweep_jobs(feed, pipeline.sink))
            assert feed.after == [] and source._jobs_at > due, "no job subreddit, no pass"
            assert "узкая лента: нет сабреддитов" in "\n".join(source.vitals())

    with patched(reddit, "JOBS_DEPTH", reddit.MAX_AGE + 1):
        try:
            reddit.RedditSource().validate()
        except SystemExit as exc:
            assert "REDDIT_JOBS_DEPTH" in str(exc)
        else:
            raise AssertionError("a narrow feed deeper than REDDIT_MAX_AGE starts")

    # And run() makes the pass after every poll, which decides for itself.
    calls = []

    class Stop(Exception):
        pass

    class Api:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    async def poll(api, sink):
        calls.append("poll")

    async def jobs(api, sink):
        calls.append("jobs")
        raise Stop

    looped = reddit.RedditSource()
    looped._poll, looped._sweep_jobs = poll, jobs
    with patched(reddit, "Reddit", Api), subreddits("forhire"):
        # Bounded: without the pass, run() sleeps out its interval for ever.
        with contextlib.suppress(Stop, TimeoutError):
            asyncio.run(asyncio.wait_for(looped.run(pipeline.sink), 5))
    assert calls == ["poll", "jobs"], calls


def test_reddit_counts_its_own_start_as_a_request():
    """A process that has just started may be seconds behind the last request
    of the one before it — every deploy is one — and Reddit counts from that."""
    polls = []

    class Api:
        url = "https://www.reddit.com/r/forhire/new.rss"

        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def entries(self, after=""):
            polls.append(asyncio.get_running_loop().time())
            raise rss.RedditFatal("HTTP 404")

    async def go():
        started = asyncio.get_running_loop().time()
        with contextlib.suppress(rss.RedditFatal):
            await reddit.RedditSource().run(None)
        return polls[0] - started

    saved = reddit.Reddit, reddit.REQUEST_GAP
    reddit.Reddit, reddit.REQUEST_GAP = Api, 0.2
    try:
        with subreddits("forhire"):
            waited = asyncio.run(go())
    finally:
        reddit.Reddit, reddit.REQUEST_GAP = saved
    assert waited >= 0.2, waited


def test_reddit_asks_reddit_for_the_page_it_means():
    """FakeFeed stands in for entries(), so this is the one place `after`
    is seen reaching the request itself."""
    sent = []

    class Resp:
        status, headers = 200, {}

        async def text(self):
            return FEED

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    class Session:
        def get(self, url, params, allow_redirects):
            sent.append(dict(params))
            return Resp()

    api = rss.Reddit(("forhire",), user_agent="ua", retries=0)
    api._session = Session()
    asyncio.run(api.entries())
    asyncio.run(api.entries("t3_1abc2de"))
    assert sent == [{"limit": "100"}, {"limit": "100", "after": "t3_1abc2de"}], sent
    assert api._params == {"limit": "100"}, "the next request starts from the top again"


def test_reddit_errors_say_what_went_wrong():
    """The statistics file each failed request under what it was, so a day of
    429s reads differently from a day of the anti-bot wall."""
    class Resp:
        def __init__(self, status, headers=None):
            self.status, self.headers = status, headers or {}

    def kind(status, body=""):
        try:
            rss.Reddit._raise_for_status(Resp(status), body)
        except rss.RedditError as exc:
            return exc.kind, exc.status
        return None

    assert kind(429) == ("429", 429)
    assert kind(503) == ("5xx", 503)
    assert kind(408) == ("timeout", 408)
    assert kind(403, "<html>whoa there</html>") == ("antibot", 403)
    assert kind(404, "{}") == ("fatal", 404)
    try:
        rss.parse("<html>nope</html>")
    except rss.RedditError as exc:
        assert exc.kind == "notfeed"
    else:
        raise AssertionError("a page that is not a feed must not parse")

    api = rss.Reddit(("forhire",), user_agent="ua", retries=2)
    tries = []

    async def throttled(after=""):
        tries.append(1)
        if len(tries) < 3:
            raise rss.RedditError("HTTP 429", kind="429")
        return FEED

    api._attempt = throttled
    base, rss.RETRY_BASE = rss.RETRY_BASE, 0.001
    try:
        asyncio.run(api.entries())
    finally:
        rss.RETRY_BASE = base
    assert api.errors == Counter({"429": 2}), "the attempts the backoff sat out still count"


def test_platform_counters_stay_out_of_the_feed_reports():
    today = store.day()
    store.bump_platform("demoplat", "poll", 3)
    store.bump("demoplat:feed", "seen", 2)
    feeds = store.stats_between(today, today)
    assert "demoplat" not in feeds, "a platform's own counters are not one more feed"
    assert feeds["demoplat:feed"]["seen"] >= 2
    assert store.platform_stats(today, today)["demoplat"]["poll"] >= 3
    assert store.GLOBAL not in store.platform_stats(today, today), "bookkeeping is not a platform"
    assert "poll" not in store.stats_by_day(today, today).get(today, {})
    try:
        store.bump_platform("demoplat:feed", "poll")
    except ValueError:
        pass
    else:
        raise AssertionError("a feed key is not a platform name")


def test_mail_counts_its_cycles_strangers_and_replies():
    """The mailbox's own numbers: cycles and why they failed, letters that are
    no forum's at all, and what the headers stopped before a model saw it."""
    sent = []
    sink = collecting(sent)
    source = mail.FORUMS[0].source
    today = store.day()
    before = store.stats_between(today, today).get(source, {})
    ops_before = store.platform_stats(today, today).get("mail", {})
    saved = mail.POLL, mail._fails, mail._last_lag
    try:
        asyncio.run(mail._handle(letter(x_discourse_topic_id="77001"), 0, sink))
        asyncio.run(mail._handle(letter(
            x_discourse_topic_id="77001", in_reply_to="<topic/77001@community.n8n.io>",
        ), 0, sink))
        asyncio.run(mail._handle(b"Subject: password reset\r\n\r\nhello", 0, sink))

        cycles = []

        async def cycle(sink):
            cycles.append(1)
            if len(cycles) == 1:
                raise mail.imaplib.IMAP4.error("AUTHENTICATIONFAILED")
            raise asyncio.CancelledError

        mail.POLL = 0
        with contextlib.suppress(asyncio.CancelledError):
            with patched(mail, "_cycle", cycle):
                asyncio.run(mail.MailSource().run(None))
        vitals = mail.MailSource().vitals()
    finally:
        mail.POLL, mail._fails, mail._last_lag = saved

    after = store.stats_between(today, today)[source]
    delta = {kind: n - before.get(kind, 0) for kind, n in after.items()}
    assert [p.external_id for p in sent] == ["77001"], "the reply stays out of the queue"
    assert delta["letters"] == 2 and delta["rej:reply"] == 1
    ops = store.platform_stats(today, today)["mail"]
    ops_delta = {kind: n - ops_before.get(kind, 0) for kind, n in ops.items()}
    assert ops_delta["letters"] == 3 and ops_delta["foreign"] == 1, \
        "a letter that is no forum's is counted, just not against a forum"
    assert ops_delta["cycle"] == 2 and ops_delta["cycle_fail"] == 1
    assert ops_delta["err:imap"] == 1, "and the failure says it was the mailbox"
    assert vitals[0] == "⚠️ неудачных циклов: 1", "a failure first, a line of its own"
    assert "последнее письмо" in vitals[1] and "от форума до разбора" in vitals[1], vitals
    assert "циклов" in vitals[2], vitals


@contextlib.contextmanager
def patched(owner, name, value):
    saved = getattr(owner, name)
    setattr(owner, name, value)
    try:
        yield
    finally:
        setattr(owner, name, saved)


def test_stats_for_a_platform_has_columns_that_fit_it():
    """The wide table describes the model pipeline. A forum has a step in front
    of it — the letters its headers stopped — and a subreddit's report is worth
    nothing without the polls that did not come back."""
    from aiogram.types import InputRichMessage

    mail_blocks = bot.render_platform_stats(
        "mail", "Почта за 7 дн.",
        {"mail:n8n": {"letters": 14, "seen": 9, "passed": 4, "orders": 3, "maybe": 1,
                      "dupes": 1, "rej:reply": 5, "rej:vacancy": 1}},
        {"cycle": 1400, "cycle_fail": 2, "err:imap": 2, "letters": 17, "foreign": 3},
        {"mail:n8n": "n8n · Jobs"}, {"2026-01-01": {"letters": 14, "seen": 9, "orders": 3}},
    )
    text = bot._plain(mail_blocks)
    for expected in ("Писем", "Новых тем", "Прошло фильтр", "Спорные", "n8n · Jobs",
                     "циклов · 1400", "ошибка: IMAP · 2", "не с форумов · 3",
                     "ответ в уже известной теме · 5",
                     "вакансия в штат", "писем 14", "01.01"):
        assert expected in text, (expected, text)
    assert "🎯" not in text, "the word-list label is gone with the word list"

    reddit_blocks = bot.render_platform_stats(
        "reddit", "Reddit за сегодня",
        {"reddit:forhire": {"seen": 40, "passed": 6, "orders": 2, "maybe": 1}},
        {"poll": 288, "poll_fail": 4, "err:429": 3, "err:antibot": 1, "fetched": 900,
         "fresh": 40}, {"reddit:forhire": "r/forhire"}, {},
    )
    text = bot._plain(reddit_blocks)
    for expected in ("Сабреддит", "Прошло фильтр", "r/forhire", "опросов · 288",
                     "ошибка: 429 · 3", "ошибка: анти-бот · 1", "новых · 40"):
        assert expected in text, (expected, text)
    for blocks in (mail_blocks, reddit_blocks):
        InputRichMessage(blocks=blocks).model_dump(exclude_none=True)

    polls_only = bot._plain(bot.render_platform_stats("reddit", "x", {}, {"poll": 5}, {}, {}))
    assert "опросов · 5" in polls_only, "a platform that read nothing still shows it tried"
    assert "Ни одного" in bot._plain(bot.render_platform_stats("reddit", "x", {}, {}, {}, {}))


def test_stats_routes_a_platform_by_name():
    captured = []

    async def catch_rich(chat_id, thread_id, blocks):
        captured.append(bot._plain(blocks))

    store.bump("reddit:routedsub", "seen", 2)
    store.bump_platform("reddit", "poll")
    saved = bot._send_rich
    bot._send_rich = catch_rich
    try:
        asyncio.run(bot.cmd_stats(Msg(), args("reddit")))
        assert "Reddit за сегодня" in captured[-1] and "Сабреддит" in captured[-1]
        assert "опросов" in captured[-1], "the platform's own counters come with it"

        asyncio.run(bot.cmd_stats(Msg(), args("7 reddit")))
        assert bot._day(store.day()) in captured[-1], "a longer range brings the day rows"

        asyncio.run(bot.cmd_stats(Msg(), args("reddit:")))
        assert "«reddit:»" in captured[-1] and "reddit:routedsub" in captured[-1], \
            "with the colon it is the per-feed view it always was"
    finally:
        bot._send_rich = saved


def test_recap_compares_platforms():
    data = {"telegram:-1001": {"seen": 40, "orders": 2},
            "telegram:-1002": {"seen": 10, "orders": 1},
            "reddit:forhire": {"seen": 9, "orders": 1, "maybe": 2},
            "mail:n8n": {"seen": 5, "orders": 4}}
    text = bot._plain(bot.render_stats("Итоги", data, {}, [], {})[0])
    assert "Платформа" in text and "Почта" in text and "Reddit" in text
    assert text.index("Почта") < text.index("Telegram"), "the platform with more orders leads"
    only = {"telegram:-1001": {"seen": 40, "orders": 2}}
    assert "Платформа" not in bot._plain(bot.render_stats("Итоги", only, {}, [], {})[0]), \
        "one platform is the Итого line already"


def test_status_prints_what_each_platform_says_about_itself():
    saved_health, saved_vitals = dict(registry.health), bot.source_vitals
    registry.health.clear()
    bot.source_vitals = lambda: {"reddit": ["выдача на 31ч назад"], "ghost": ["никто не спросит"]}
    try:
        registry.beat("reddit")
        text = "\n".join(bot.status_lines())
        assert "<li>выдача на 31ч назад</li>" in text, "under reddit's own line"
        assert "никто не спросит" not in text, "only for a source that is supervised"
    finally:
        registry.health.clear()
        registry.health.update(saved_health)
        bot.source_vitals = saved_vitals
    assert registry.vitals([object(), reddit.RedditSource()]).keys() == {"reddit"}, \
        "vitals() is optional"


# --- hacker news -------------------------------------------------------------
# Hits as Algolia's search_by_date returns them, trimmed. The order is a real
# one from June 2026's freelancer thread; the link is copied from a real hiring
# post, visible text cut short with "..." the way HN renders a long URL.

HN_FREELANCER, HN_HIRING = (
    {t.key: t for t in hn_threads.THREADS}[key] for key in ("freelancer", "hiring")
)
HN_STORY = {"id": 48358236, "title": "Ask HN: Freelancer? Seeking freelancer? (June 2026)",
            "author": "jon_north", "created_at": 1780332004, "comments": 32}
HN_ORDER = {
    "_tags": ["comment", "author_fnmnlmusic", "story_48358236"],
    "author": "fnmnlmusic",
    "comment_text": (
        "SEEKING FREELANCER | Remote (US+EU only)<p>Stack: Vue3, Ruby+Sinatra, Postgres,"
        " Railway, Cloudflare<p>We&#x27;ve built a new platform in the electronic music"
        " space and need help with design, UI&#x2F;UX, and infrastructure.<p>Please email"
        " ${this_username}@gmail.com if this sounds like a fit."
    ),
    "created_at_i": 1780341157, "objectID": "48361270",
    "parent_id": 48358236, "story_id": 48358236,
    "story_title": "Ask HN: Freelancer? Seeking freelancer? (June 2026)",
}
HN_LINKED = dict(
    HN_ORDER, objectID="48361271",
    comment_text=(
        "Tether | Remote<p>- Technical Lead (GPU Infrastructure): <a href=\"https:&#x2F;&#x2F;"
        "careers.tether.io&#x2F;o&#x2F;technical-lead-gpu-infrastructure-pakistan?source=Hackernews\""
        " rel=\"nofollow\">https:&#x2F;&#x2F;careers.tether.io&#x2F;o&#x2F;technical-lead-gpu-"
        "infrastructur...</a>"
    ),
)
HN_REPLY = {
    "author": "dunefox", "comment_text": "This is &quot;Who is hiring&quot;... you&#x27;re not hiring.",
    "created_at_i": 1789900885, "objectID": "49774482",
    "parent_id": 49686668, "story_id": 49522897,
}


class FakeAlgolia:
    """hn.api.Algolia, minus the network. Its paging and retries are tested separately."""

    def __init__(self, stories=None, hits=(), error=None, failing=None):
        self.found = dict(stories or {})
        self.hits = list(hits)
        self.error = error
        # {thread key: what its search raises} — one search breaking alone.
        self.failing = dict(failing or {})
        self.searched: list[str] = []
        self.asked: list[tuple[list[int], int]] = []
        self.errors = Counter()

    async def stories(self, thread, since):
        self.searched.append(thread.key)
        if self.error or thread.key in self.failing:
            raise self.error or self.failing[thread.key]
        return list(self.found.get(thread.key, []))

    async def comments(self, story_ids, since):
        self.asked.append((list(story_ids), since))
        if self.error:
            raise self.error
        return list(self.hits)


@contextlib.contextmanager
def hn_reading(*keys: str, threads: tuple | None = None):
    """HN_THREADS, and the list it picks from, for the length of one test."""
    saved = hn.WANTED, hn.THREADS
    hn.WANTED = list(keys)
    if threads is not None:
        hn.THREADS = threads
    try:
        yield
    finally:
        hn.WANTED, hn.THREADS = saved


HN_MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August",
             "September", "October", "November", "December")


def hn_title(thread: str, at: float) -> str:
    """A thread's title for the month `at` falls in, spelled the way HN does."""
    moment = datetime.fromtimestamp(at, UTC)
    return f"{thread} ({HN_MONTHS[moment.month - 1]} {moment.year})"


def hn_story(story_id: int, age: int = 60,
             thread: str = "Ask HN: Freelancer? Seeking freelancer?") -> dict:
    """A story posted `age` seconds ago, titled for the month it was posted in."""
    at = int(time.time()) - age
    return dict(HN_STORY, id=story_id, title=hn_title(thread, at), created_at=at)


def hn_at(year: int, month: int, day: int, hour: int = 12) -> int:
    return int(datetime(year, month, day, hour, tzinfo=UTC).timestamp())


@contextlib.contextmanager
def hn_alerts():
    """notify.alert as a list, and no month already reported missing."""
    sent: list[str] = []

    async def catch(text):
        sent.append(text)

    saved = notify.alert
    notify.alert = catch
    store.conn().execute("DELETE FROM hn_missing")
    try:
        yield sent
    finally:
        notify.alert = saved


def hn_hit(hit: dict, story_id: int, comment_id: int, age: int = 60, **extra) -> dict:
    """A hit moved into another story and re-dated, so a poll reads it as new."""
    parent = extra.pop("parent_id", story_id)
    return dict(hit, objectID=str(comment_id), story_id=story_id, parent_id=parent,
                created_at_i=int(time.time()) - age, **extra)


def test_hn_reads_a_comment_the_way_algolia_writes_one():
    p = hn.normalize(HN_ORDER, HN_FREELANCER, HN_STORY["title"])
    assert p.source == "hn:freelancer" and p.platform == "hn"
    assert p.external_id == "48361270"
    assert p.url == "https://news.ycombinator.com/item?id=48361270", "the post itself, not the thread"
    assert p.author == "fnmnlmusic", "the email in the post is spelled from the handle"
    assert p.created_at == 1780341157
    assert p.about == HN_STORY["title"] and p.context == (), \
        "stage 2 is told which thread it is reading, and nothing else"
    assert p.text.startswith("SEEKING FREELANCER | Remote (US+EU only)\n\nStack: Vue3"), \
        "each <p> is a paragraph of its own"
    assert "We've built" in p.text and "UI/UX" in p.text, "entities are decoded"
    assert "<p>" not in p.text

    linked = hn.normalize(HN_LINKED, HN_HIRING)
    assert ("https://careers.tether.io/o/technical-lead-gpu-infrastructure-pakistan"
            "?source=Hackernews") in linked.text, "the href is kept, it is where to apply"
    assert "infrastructur..." not in linked.text, "and not the cut-short text HN shows"
    assert linked.about == "" and linked.context == (), "no title, nothing to say where"

    assert hn.plain("budget &lt;$500, need &gt;2 years") == "budget <$500, need >2 years", \
        "a tag is taken off before an entity is decoded, never after"
    assert hn.plain("email join&lt;at&gt;oneleet&lt;dot&gt;com") == "email join<at>oneleet<dot>com"


def test_hn_skips_what_is_not_a_post():
    assert hn.normalize(HN_REPLY, HN_HIRING) is None, \
        "a reply under somebody's post is an answer to an order, not one"
    for text in ("[flagged]", "[dead]", "[deleted]", "", None):
        assert hn.normalize(dict(HN_ORDER, comment_text=text), HN_FREELANCER) is None, text
    assert hn.normalize(dict(HN_ORDER, objectID=""), HN_FREELANCER) is None, \
        "a comment with no id cannot be claimed, so it is not delivered"
    assert hn.normalize({k: v for k, v in HN_ORDER.items() if k != "story_id"},
                        HN_FREELANCER) is None


def test_hn_threads_are_found_by_title_whoever_posts_them():
    assert HN_HIRING.matches("Ask HN: Who is hiring? (September 2026)")
    assert not HN_HIRING.matches("Ask HN: Who wants to be hired? (September 2026)"), \
        "job seekers, not clients"
    for title in (
        "Ask HN: Freelancer? Seeking freelancer? (September 2026)",
        # November 2025's, the first one whoishiring did not post, had no month.
        "Ask HN: Freelancer? Seeking freelancer?",
    ):
        assert HN_FREELANCER.matches(title), title
    for title in (
        'Ask HN: "Freelancer? Seeking freelancer?" threads gone?',
        "Ask HN: No more freelancer thread from whoishiring?",
        "Ask HN: Freelancer? Seeking freelancer? (September 2026) — a recap",
    ):
        assert not HN_FREELANCER.matches(title), f"a post about the thread: {title}"
    assert not HN_FREELANCER.author, "nobody owns that thread since November 2025"
    assert HN_HIRING.author == "whoishiring"


def test_hn_feeds_the_same_queue_as_the_others():
    """The interface check: a poll lands in the one queue, deduped by the core,
    and each read starts where the last one left off."""
    sid, new_sid = 91000001, 91000002
    story = hn_story(sid)
    order = hn_hit(HN_ORDER, sid, 91000011)
    reply = hn_hit(HN_REPLY, sid, 91000012, parent_id=91000011)
    api = FakeAlgolia({"freelancer": [story]}, [order, reply, dict(order)])
    source = hn.HNSource()
    with hn_reading("freelancer"):
        started = int(time.time())
        asyncio.run(source._poll(api, pipeline.sink))
        assert [(p.source, p.external_id) for p in drain()] == [("hn:freelancer", "91000011")], \
            "the order once, the reply never"
        (ids, since), = api.asked
        assert ids == [sid] and abs(since - (started - hn.MAX_AGE)) <= 2, \
            "a thread never read before is read back to HN_MAX_AGE, and no further"

        asyncio.run(source._poll(api, pipeline.sink))
        assert drain() == [], "the same answer twice is one post"
        assert api.searched == ["freelancer", "freelancer"], "the threads are searched for every poll"
        _, since = api.asked[-1]
        assert abs(since - (started - hn.OVERLAP)) <= 2, \
            "the next read starts an overlap behind the last one, for Algolia's indexing lag"

        # A new month's thread turns up: it has never been read, so this read
        # reaches back to MAX_AGE once, for every thread — the rest is repeats.
        api.found["freelancer"] = [story, hn_story(new_sid, age=60)]
        asyncio.run(source._poll(api, pipeline.sink))
        ids, since = api.asked[-1]
        assert set(ids) == {sid, new_sid} and since <= int(time.time()) - hn.MAX_AGE + 2
        assert drain() == []

        # A restart forgets the cursor, not the ledger.
        asyncio.run(hn.HNSource()._poll(FakeAlgolia({"freelancer": [story]}, [order]),
                                        pipeline.sink))
        assert drain() == [], "whatever a restart reads again was claimed already"

        # An outage costs one interval, not the adapter; a refusal goes up.
        failed = FakeAlgolia(error=hn_api.HNError("HTTP 503", kind="5xx"))
        broken = hn.HNSource()
        asyncio.run(broken._poll(failed, pipeline.sink))
        assert broken._stories is None, "and nothing is taken for having been found"
        try:
            asyncio.run(hn.HNSource()._poll(FakeAlgolia(error=hn_api.HNFatal("HTTP 400")),
                                            pipeline.sink))
        except hn_api.HNFatal:
            pass
        else:
            raise AssertionError("a request Algolia refuses must reach the supervisor")


def test_hn_counts_what_it_does():
    today = store.day()
    before = store.platform_stats(today, today).get("hn", {})
    sid = 91000101
    api = FakeAlgolia({"hiring": [hn_story(sid, thread="Ask HN: Who is hiring?")]},
                      [hn_hit(HN_ORDER, sid, 91000111),
                       hn_hit(HN_REPLY, sid, 91000112, parent_id=91000111)])
    api.errors["429"] = 1  # a retry the client sat out
    with hn_reading("hiring"):
        asyncio.run(hn.HNSource()._poll(api, pipeline.sink))
    drained = drain()
    assert [p.source for p in drained] == ["hn:hiring"]
    after = store.platform_stats(today, today)["hn"]
    for kind, n in (("poll", 1), ("fetched", 2), ("fresh", 1), ("err:429", 1)):
        assert after.get(kind, 0) - before.get(kind, 0) == n, kind
    assert not api.errors, "the client's error counts are drained into the stats"
    assert store.stats_between(today, today)["hn:hiring"]["seen"] >= 1, \
        "and the post itself is counted under its thread, like any feed"


def test_hn_says_so_once_when_a_thread_stops_being_posted():
    at = functools.partial(hn_at, 2031)
    october = {"id": 1, "title": "Ask HN: Who is hiring? (October 2031)", "author": "whoishiring",
               "created_at": at(10, 1), "comments": 300}
    with hn_alerts() as alerts, hn_reading("hiring", "freelancer"):
        early = hn.HNSource()
        early._stories = {"hiring": [], "freelancer": []}
        asyncio.run(early._check_missing(at(10, 2)))
        assert alerts == [], "before the 5th a missing thread is only a late one"

        source = hn.HNSource()
        source._stories = {"hiring": [october], "freelancer": []}
        asyncio.run(source._check_missing(at(10, 6)))
        assert len(alerts) == 1 and "Freelancer?" in alerts[0], alerts
        assert "freelancer" in alerts[0], "the alert names the key to drop from HN_THREADS"
        asyncio.run(source._check_missing(at(10, 20)))
        assert len(alerts) == 1, "once a month, not once a poll"
        restarted = hn.HNSource()
        restarted._stories = source._stories
        asyncio.run(restarted._check_missing(at(10, 21)))
        assert len(alerts) == 1, "and not once a deploy either: the month is in the database"
        asyncio.run(source._check_missing(at(11, 6)))
        assert len(alerts) == 3, "a new month is a new question, for both threads"

        assert source._missing_now(HN_FREELANCER, at(10, 6))
        assert not source._missing_now(HN_HIRING, at(10, 6))
        assert not hn.HNSource()._missing_now(HN_HIRING, at(10, 6)), \
            "not looked for yet is not missing"
        source._failed = {"freelancer"}
        assert not source._missing_now(HN_FREELANCER, at(12, 6)), \
            "a search that failed says nothing about whether the thread is there"


def test_hn_a_thread_belongs_to_the_month_in_its_title():
    at = functools.partial(hn_at, 2031)
    late = {"id": 2, "title": "Ask HN: Who is hiring? (October 2031)", "created_at": at(9, 30, 23)}
    assert hn.story_month(late) == "2031-10", "posted a little early, still October's"
    bare = {"id": 3, "title": "Ask HN: Freelancer? Seeking freelancer?", "created_at": at(11, 3)}
    assert hn.story_month(bare) == "2031-11", "no month in the title: when it was posted"
    odd = {"id": 4, "title": "Ask HN: Who is hiring? (Octember 2031)", "created_at": at(10, 1)}
    assert hn.story_month(odd) == "2031-10"
    source = hn.HNSource()
    source._stories = {"hiring": [late]}
    with hn_reading("hiring"):
        assert source.current(HN_HIRING, at(10, 6)) == [late]
        assert source.current(HN_HIRING, at(9, 30, 23)) == [], "and not September's"


def test_hn_a_new_thread_is_one_entry_in_the_list():
    """The future list of threads is data: an entry in THREADS and its key in
    HN_THREADS, and the adapter finds it, reads it, files it, names it and
    alerts about it like any other."""
    extra = hn_threads.Thread(key="gigs", label="Gigs", title=r"^Ask HN: Gigs \(\w+ \d{4}\)$",
                              query='"Ask HN: Gigs"')
    sid = 91000201
    story = hn_story(sid, thread="Ask HN: Gigs")
    api = FakeAlgolia({"gigs": [story]}, [hn_hit(HN_ORDER, sid, 91000211)])
    source = hn.HNSource()
    with hn_alerts() as alerts, hn_reading("hiring", "gigs", threads=(*hn_threads.THREADS, extra)):
        source.validate()
        assert source.titles() == {"hn:hiring": "HN · Who is hiring?", "hn:gigs": "HN · Gigs"}
        asyncio.run(source._poll(api, pipeline.sink))
        assert api.searched == ["hiring", "gigs"], "searched for like any other"
        drained = drain()
        assert [p.source for p in drained] == ["hn:gigs"] and drained[0].about == story["title"]
        lines = source.describe()
        month = story["title"].rsplit("(", 1)[1].rstrip(")")
        assert any("hn:gigs" in line and month in line for line in lines), lines
        assert any("hn:hiring" in line and "не найден" in line for line in lines), lines

        alerts.clear()
        store.conn().execute("DELETE FROM hn_missing")
        source._stories = {"hiring": [], "gigs": [dict(story, title="Ask HN: Gigs (October 2032)")]}
        asyncio.run(source._check_missing(hn_at(2032, 10, 6)))
        assert len(alerts) == 1 and "Who is hiring?" in alerts[0], alerts


def test_hn_adapter_names_no_thread():
    """What makes "a new thread is one entry" true: the adapter and the client
    read THREADS and never spell a key of their own."""
    for module in ("adapter.py", "api.py"):
        text = (pathlib.Path(hn.__file__).parent / module).read_text(encoding="utf-8")
        for thread in hn_threads.THREADS:
            assert not re.search(rf"[\"']{thread.key}[\"']", text), f"{module} names {thread.key!r}"
    import importlib

    saved, env = hn.WANTED, os.environ.pop("HN_THREADS", None)
    try:
        fresh = importlib.reload(hn)
        assert fresh.WANTED == [t.key for t in hn_threads.THREADS], \
            "unset, HN_THREADS is every thread in the list"
    finally:
        if env is not None:
            os.environ["HN_THREADS"] = env
        hn.WANTED = saved


def test_hn_refuses_a_configuration_it_cannot_read():
    source = hn.HNSource()
    with hn_reading("hiring", "freelancer"):
        source.validate()  # the shipped defaults are fine

    def refused(**patch) -> bool:
        saved = {name: getattr(hn, name) for name in patch}
        for name, value in patch.items():
            setattr(hn, name, value)
        try:
            source.validate()
        except SystemExit:
            return True
        finally:
            for name, value in saved.items():
                setattr(hn, name, value)
        return False

    assert refused(WANTED=["hiring", "hirng"]), "a typo in HN_THREADS is not read as nothing"
    assert refused(WANTED=[]), "nothing to read is not a way to run"
    assert refused(MAX_AGE=store.CLAIM_KEEP), "a comment older than its claim comes back"
    assert refused(MAX_AGE=int(hn.INTERVAL) - 1), "posts would fall between polls"
    bad = hn_threads.Thread(key="bad", label="x", title="(unclosed", query="x")
    assert refused(WANTED=["bad"], THREADS=(bad,)), "a pattern that does not compile"
    nobody = hn_threads.Thread(key="nobody", label="x", title="^x$")
    assert refused(WANTED=["nobody"], THREADS=(nobody,)), "nothing to search by"
    twice = (*hn_threads.THREADS, hn_threads.Thread(key="hiring", label="x", title="^x$", query="x"))
    assert refused(THREADS=twice), "two threads under one feed name"
    upper = hn_threads.Thread(key="Hiring", label="x", title="^x$", query="x")
    assert refused(WANTED=["hiring"], THREADS=(upper,)), "a key HN_THREADS could not spell"


def test_hn_reads_past_algolia_s_thousand_hit_ceiling():
    """A search answers with 1000 hits at most, newest first, and `page` does not
    reach past them. The rest is read by moving the upper bound down."""
    everything = [{"objectID": str(i), "created_at_i": 1000 + i // 2} for i in range(2500)]
    asked: list[str] = []

    async def fake_get(path, params):
        asked.append(params["numericFilters"])
        low, high = None, None
        for part in params["numericFilters"].split(","):
            if part.startswith("created_at_i>") and not part.startswith("created_at_i>="):
                low = int(part.split(">", 1)[1])
            elif part.startswith("created_at_i<="):
                high = int(part.split("<=", 1)[1])
        hits = sorted(
            (h for h in everything
             if h["created_at_i"] > low and (high is None or h["created_at_i"] <= high)),
            key=lambda h: -h["created_at_i"],
        )
        return {"hits": hits[:hn_api.MAX_HITS], "nbHits": len(hits)}

    api = hn_api.Algolia()
    api._get = fake_get
    got = asyncio.run(api._search({"tags": "comment"}, 1000))
    assert len(got) == 2498, "every hit newer than `since`, each once"
    assert len({h["objectID"] for h in got}) == len(got)
    assert len(asked) == 3 and asked[0] == "created_at_i>1000", asked
    assert asked[1].startswith("created_at_i>1000,created_at_i<="), \
        "the next request stops where the last one's oldest hit was"

    # And a small answer is one request.
    asked.clear()
    assert len(asyncio.run(api._search({"tags": "comment"}, 2240))) == 18 and len(asked) == 1

    # An answer that does not say how many there are is read on while it is full:
    # read as zero, the count stopped at the first thousand.
    async def uncounted(path, params):
        body = await fake_get(path, params)
        del body["nbHits"]
        return body

    api._get = uncounted
    asked.clear()
    assert len(asyncio.run(api._search({"tags": "comment"}, 1000))) == 2498 and len(asked) == 3

    # Stories are checked against the thread's own title, not taken on the search's word.
    async def stories_get(path, params):
        assert params["tags"] == "story" and params["query"] == HN_FREELANCER.query
        return {"hits": [
            {"objectID": "3", "title": "Ask HN: Freelancer? Seeking freelancer? (July 2026)",
             "created_at_i": 30, "num_comments": 20, "author": "jon_north"},
            {"objectID": "2", "title": 'Ask HN: "Freelancer? Seeking freelancer?" threads gone?',
             "created_at_i": 20},
            {"objectID": "1", "title": "Ask HN: Freelancer? Seeking freelancer? (June 2026)",
             "created_at_i": 10, "num_comments": 32, "author": "jon_north"},
            {"title": "Ask HN: Freelancer? Seeking freelancer? (May 2026)", "created_at_i": 5},
        ], "nbHits": 4}

    api._get = stories_get
    found = asyncio.run(api.stories(HN_FREELANCER, 0))
    assert [s["id"] for s in found] == [1, 3], \
        "matching titles only, oldest first, and one with no id skipped rather than fatal"
    assert found[1] == {"id": 3, "title": "Ask HN: Freelancer? Seeking freelancer? (July 2026)",
                        "author": "jon_north", "created_at": 30, "comments": 20}


def test_hn_tells_a_wait_from_a_dead_end():
    hn_api.Algolia.raise_for_status(200, {}, "")  # a good response raises nothing
    for status in (408, 429, 500, 503):
        try:
            hn_api.Algolia.raise_for_status(status, {"Retry-After": "7"}, "busy")
        except hn_api.HNFatal as exc:
            raise AssertionError(f"HTTP {status} is worth retrying") from exc
        except hn_api.HNError as exc:
            assert exc.retry_after == 7.0, "the server's own wait is kept"
        else:
            raise AssertionError(f"HTTP {status} must not pass as success")
    for status in (400, 403, 404):
        try:
            hn_api.Algolia.raise_for_status(status, {}, "no")
        except hn_api.HNFatal:
            pass
        else:
            raise AssertionError(f"HTTP {status} is not going to change")
    for body in ("<html>proxy error</html>", '{"message": "nope"}', "[]"):
        try:
            hn_api.parse(body)
        except hn_api.HNFatal as exc:
            raise AssertionError("a body that is not a search is a blip, not a refusal") from exc
        except hn_api.HNError as exc:
            assert exc.kind == "notjson"
        else:
            raise AssertionError(f"{body!r} must not read as an empty month")
    assert hn_api.parse('{"hits": [], "nbHits": 0}')["hits"] == []

    # A failed attempt is retried, counted, and given up on with the last reason.
    calls = []

    async def flaky(path, params):
        calls.append(path)
        raise hn_api.HNError("HTTP 503", kind="5xx")

    api = hn_api.Algolia(retries=1)
    api._attempt = flaky
    saved = hn_api.RETRY_BASE
    hn_api.RETRY_BASE = 0.0
    try:
        asyncio.run(api._get("search_by_date", {}))
    except hn_api.HNFatal as exc:
        raise AssertionError("a run of 503s is not a refusal") from exc
    except hn_api.HNError as exc:
        assert exc.kind == "5xx" and "2 attempts" in str(exc)
    else:
        raise AssertionError("a request that never answered must not pass as one")
    finally:
        hn_api.RETRY_BASE = saved
    assert len(calls) == 2 and api.errors["5xx"] == 2, "every attempt is counted"


def test_hn_reports_on_itself():
    source = hn.HNSource()
    with hn_reading("hiring", "freelancer"):
        assert source.titles() == {
            "hn:hiring": "HN · Who is hiring?",
            "hn:freelancer": "HN · Freelancer? Seeking freelancer?",
        }, "one feed per thread, not per month"
        assert all("ещё не искали" in line for line in source.describe())
        story = hn_story(1, age=0, thread="Ask HN: Who is hiring?")
        source._stories = {"hiring": [story], "freelancer": []}
        source._latest["hiring"] = int(time.time()) - 7200
        hiring, freelancer = source.describe()
        month = story["title"].rsplit("(", 1)[1].rstrip(")")
        assert "<code>hn:hiring</code>" in hiring and month in hiring
        assert f'href="{hn.ITEM}1"' in hiring and "последний пост 2ч назад" in hiring
        assert "не найден" in freelancer
        assert "HN_THREADS" in source.legend()[0]
        *warnings, found, today = source.vitals()
        assert all(w.startswith("⚠️") for w in warnings), "what is wrong comes first, marked"
        assert found.startswith("треды: hiring ✓"), found
        assert today.startswith("сегодня: опросов")
        source._failed = {"hiring"}
        assert "hiring ⚠️ поиск треда не удался" in source.vitals()[-2]

        built = registry.load(["telegram", "reddit", "hn"])
        assert [s.name for s in built] == ["telegram", "reddit", "hn"]
        assert isinstance(built[2], hn.HNSource)
        assert registry.owner(built, "https://news.ycombinator.com/item?id=1") is not built[2], \
            "the threads are configuration: /add never reaches this source"

    text = bot._plain(bot.render_platform_stats(
        "hn", "Hacker News за сегодня",
        {"hn:hiring": {"seen": 250, "passed": 12, "orders": 3, "maybe": 2}},
        {"poll": 144, "err:notjson": 1, "no_thread": 1},
        {"hn:hiring": "HN · Who is hiring?"}, {},
    ))
    assert "Тред" in text and "HN · Who is hiring?" in text, text
    assert "опросов · 144" in text and "ошибка: не JSON · 1" in text
    assert "тред за месяц не найден · 1" in text
    assert "hn" in bot.help_text(admin=True), "the menus name the platform"


def test_hn_a_sink_that_breaks_leaves_nothing_unread():
    """The cursor moves once the posts are handed over, not before: a poll that
    dies halfway is read again from where it started."""
    sid = 91000301
    story = hn_story(sid)
    hits = [hn_hit(HN_ORDER, sid, 91000310 + n, age=600 - n) for n in range(3)]
    api = FakeAlgolia({"freelancer": [story]}, hits)
    calls = {"n": 0}

    async def locked(post):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("database is locked")
        return await pipeline.sink(post)

    source = hn.HNSource()
    with hn_reading("freelancer"):
        try:
            asyncio.run(source._poll(api, locked))
        except RuntimeError:
            pass
        else:
            raise AssertionError("a sink that raises reaches the supervisor")
        assert source._asked == {}, "nothing counts as read"
        assert [p.external_id for p in drain()] == ["91000310"]
        asyncio.run(source._poll(api, pipeline.sink))
        assert [p.external_id for p in drain()] == ["91000311", "91000312"], \
            "the rest arrive with the next poll, and the first is not sent twice"


def test_hn_one_broken_search_does_not_stop_the_others():
    sid_hiring, sid_free = 91000401, 91000402
    hiring = hn_story(sid_hiring, thread="Ask HN: Who is hiring?")
    free = hn_story(sid_free)
    hits = [hn_hit(HN_ORDER, sid_hiring, 91000411), hn_hit(HN_ORDER, sid_free, 91000412)]
    source = hn.HNSource()
    with hn_alerts() as alerts, hn_reading("hiring", "freelancer"):
        asyncio.run(source._poll(FakeAlgolia({"hiring": [hiring], "freelancer": [free]}, hits),
                                 pipeline.sink))
        assert len(drain()) == 2

        # At the next poll the hiring search breaks. The freelancer thread, and
        # the hiring story already found, are still read.
        broken = FakeAlgolia({"freelancer": [free]},
                             [hn_hit(HN_ORDER, sid_hiring, 91000413),
                              hn_hit(HN_ORDER, sid_free, 91000414)],
                             failing={"hiring": hn_api.HNFatal("HTTP 400: bad query")})
        asyncio.run(source._poll(broken, pipeline.sink))
        assert sorted(p.external_id for p in drain()) == ["91000413", "91000414"]
        assert set(broken.asked[-1][0]) == {sid_hiring, sid_free}
        assert source._failed == {"hiring"} and broken.searched == ["hiring", "freelancer"]
        assert not any("Who is hiring?" in text for text in alerts), \
            "a search that failed is not a thread gone"

        # It comes back.
        asyncio.run(source._poll(FakeAlgolia({"hiring": [hiring], "freelancer": [free]}),
                                 pipeline.sink))
        assert source._failed == set(), "and the next poll's search clears it"

    # The very first search has nothing to fall back on: that poll fails.
    first = hn.HNSource()
    with hn_reading("hiring", "freelancer"):
        asyncio.run(first._poll(
            FakeAlgolia({"hiring": [hiring]}, failing={"freelancer": hn_api.HNError("503")}),
            pipeline.sink,
        ))
    assert first._stories is None


def test_a_source_that_never_gets_a_clean_cycle_is_alerted_however_long_it_waits():
    """A polling source waits out its interval first and asks second. One whose
    first request fails every time ran for minutes before each crash, and used
    to read as recovered every time — so it was never alerted about at all."""

    class Patient:
        name = "patient"
        runs = 0

        async def run(self, sink):
            Patient.runs += 1
            raise RuntimeError("HTTP 400")

    class Flaky:
        name = "flaky"
        runs = 0

        async def run(self, sink):
            Flaky.runs += 1
            registry.beat("flaky")  # a clean cycle, then the crash
            raise RuntimeError("one bad cycle")

    sent = []

    async def catch(text):
        sent.append(text)

    async def go(source):
        task = asyncio.create_task(registry.supervise(source, None))
        for _ in range(2000):
            if type(source).runs >= 4:
                break
            await asyncio.sleep(0)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    quiet = logging.getLogger("src.tgparser.core.registry")
    saved = (quiet.level, registry.RESTART_MIN, registry.RESTART_MAX, registry.STABLE_AFTER,
             notify.alert, dict(registry.health))
    quiet.setLevel(logging.CRITICAL)
    # Every run "lasts": all that is left to tell them apart is the clean cycle.
    registry.RESTART_MIN = registry.RESTART_MAX = registry.STABLE_AFTER = 0.0
    notify.alert = catch
    try:
        asyncio.run(go(Patient()))
        asyncio.run(go(Flaky()))
    finally:
        (level, registry.RESTART_MIN, registry.RESTART_MAX, registry.STABLE_AFTER,
         notify.alert, health) = saved
        quiet.setLevel(level)
        registry.health.clear()
        registry.health.update(health)
    assert len(sent) == 1 and "patient" in sent[0], sent
    assert not any("flaky" in text for text in sent), \
        "a source that keeps getting clean cycles in is only unlucky, not down"


# --- the journal -------------------------------------------------------------

def journalled(source: str, external_id: str) -> dict:
    """One post's journal row, its JSON columns read."""
    row = store.journal_row(source, external_id)
    assert row is not None, f"no journal row for {source}/{external_id}"
    out = dict(row)
    for key in ("post", "stage1", "stage2", "dup", "score", "reply", "card"):
        if out[key]:
            out[key] = json.loads(out[key])
    return out


def judge(kw) -> object:
    """A provider with opinions, by keyword: stage 1 lets through whatever says
    "нужен", stage 2 sorts the rest. An order's fields are its own words, so
    two orders are never one to dedup, nor to any other check's orders."""
    system, user = kw["messages"][0]["content"], kw["messages"][1]["content"]
    if system == llm.CLASSIFY_PROMPT:
        parts = re.split(r"### (\d+)\n", user)[1:]
        keep = [int(parts[i]) for i in range(0, len(parts), 2) if "нужен" in parts[i + 1]]
        return answered(json.dumps({"ids": keep}))
    text = user.split("CANDIDATE:\n", 1)[1]
    if "SMM" in text:
        return answered(json.dumps({"is_order": True, "reject": "not_dev", "dev_evidence": None,
                                    "title": "SMM", "stack": [], "description": "Вести соцсети."}))
    if "просто" in text or "нужен" not in text:
        return answered('{"is_order": false, "reject": null}')
    if "пустой" in text:
        return answered(json.dumps({"is_order": True, "reject": None, "dev_evidence": None,
                                    "title": "", "stack": [], "description": ""}))
    return answered(json.dumps({"is_order": True, "reject": None, "dev_evidence": text[:40],
                                "title": text[:40], "stack": [], "description": text,
                                "red_flags": []}))


def gibberish(seed: int, words: int = 8) -> str:
    """Words nobody else's order shares, for an order dedup must leave alone."""
    rng = random.Random(seed)
    return " ".join("".join(rng.choice("бвгджзклмнпрстфхцчшщ") + rng.choice("аеиоуы")
                            for _ in range(3)) for _ in range(words))


@contextlib.contextmanager
def wired(sent: list, refreshed: list | None = None):
    """Cards into a list, no draft and no score: what a check of the journal
    needs from the rest of the pipeline."""
    async def deliver(order_id, payload, links):
        sent.append(order_id)

    async def refresh(order_id, payload, links):
        if refreshed is not None:
            refreshed.append(order_id)

    async def nothing(*args, **kwargs):
        return None

    saved = notify.deliver, notify.refresh, llm.draft_reply, cfg.score_tiers
    notify.deliver, notify.refresh, llm.draft_reply = deliver, refresh, nothing
    cfg.score_tiers = frozenset()
    try:
        yield
    finally:
        notify.deliver, notify.refresh, llm.draft_reply, cfg.score_tiers = saved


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
    sent, refreshed = [], []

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

    with provider(create), quick_pipeline(), wired(sent, refreshed):
        asyncio.run(go())

    got = {key: journalled(feed, key) for key in texts}
    assert {k: (v["outcome"], v["reason"]) for k, v in got.items()} == {
        "order": ("order", None), "repost": ("dup", None), "chatter": ("stage1", None),
        "smm": ("rejected", "not_dev"), "nothing": ("not_order", None),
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
    assert second["answer"]["reject"] == "not_dev", "the answer as the model gave it"
    assert got["nothing"]["stage2"]["answer"]["is_order"] is False, \
        "a post that is no order at all keeps the answer that said so"
    assert got["order"]["stage2"]["answer"]["tier"] == "a"
    assert got["order"]["order_id"] and got["empty"]["order_id"]
    assert sorted(sent) == sorted([got["order"]["order_id"], got["empty"]["order_id"]]), sent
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
    vacancy = {"is_order": True, "reject": "vacancy", "title": None, "description": "",
               "stack": []}
    order = {"is_order": True, "reject": None, "dev_evidence": None, "title": "", "stack": [],
             "description": None}

    async def fake_json_call(model, system, user, check=None):
        candidate = user.split("CANDIDATE:\n", 1)[1]
        return dict(vacancy if any(t == candidate for t, _ in listings.values()) else order)

    assert pipeline.stage_2_outcome(dict(vacancy, tier="v")) == ("order", "vacancy")
    assert pipeline.stage_2_outcome(dict(order, tier="b")) == ("order", None), \
        "an answer with nothing in it is delivered, so eval measures it as delivered"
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
    assert sorted(sent) == sorted(got[k]["order_id"] for k in cards), sent
    assert all(c["from_text"] for c in cards.values())

    role = cards["role"]
    assert role["tier"] == "v" and role["title"] == "Senior Widget Engineer", role
    assert role["description"] == listings["role"][0]
    card = bot.render(role, ["https://t.me/c/43/role"])
    assert card.startswith("💼 <b>Вакансия · Senior Widget Engineer</b>"), card
    assert "Acme Widgets" in card, "the company and the place are on the card"

    title = cards["long"]["title"]
    assert cards["long"]["tier"] == "b", "no quote: a doubtful card, not a lost one"
    assert title.endswith("…") and len(title) <= pipeline.TITLE_FROM_TEXT + 1, title
    assert long_line.startswith(title[:-1]), \
        "the first line with a letter in it, not a rule of underscores, cut at a word"
    assert cards["hard"]["title"] == no_space[:pipeline.TITLE_FROM_TEXT] + "…", \
        "a line with no space to cut at past the first word is cut where it has to be"
    assert cards["bare"]["title"] == cards["bare2"]["title"] == "Заказ", \
        "no word to take: named for what it is"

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


def test_an_order_keeps_its_score_its_draft_and_where_its_card_went():
    """The score and the draft as asked — model, prompt, answer — and the
    topics and DMs the card reached: `order` alone says it was stored, not
    that anybody saw it. Every prompt answered under keeps its text."""
    feed = "journal:card"
    texts = {"good": "нужен " + gibberish(301), "mute": "нужен " + gibberish(302)}
    sent = []

    async def create(**kw):
        system, user = kw["messages"][0]["content"], kw["messages"][1]["content"]
        if system in (llm.CLASSIFY_PROMPT, llm.PARSE_PROMPT):
            return judge(kw)
        if gibberish(302) in user:
            return answered("no JSON here")
        if system == llm.score_prompt():
            return answered(json.dumps({"fit": ["Python"], "gaps": [], "cases": [],
                                        "stale": False, "score": 4}))
        return answered(json.dumps({"reply": "Hi! Fixed price first."}))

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
    saved = notify.deliver, notify.refresh, cfg.score_tiers, cfg.reply_tiers, cfg.dry_run
    notify.deliver, cfg.score_tiers, cfg.reply_tiers, cfg.dry_run = \
        deliver, frozenset({"a"}), frozenset({"a"}), False
    try:
        with provider(create), quick_pipeline():
            asyncio.run(go())
    finally:
        notify.deliver, notify.refresh, cfg.score_tiers, cfg.reply_tiers, cfg.dry_run = saved

    good, mute = journalled(feed, "good"), journalled(feed, "mute")
    assert good["outcome"] == mute["outcome"] == "order" and len(sent) == 2
    score = good["score"]
    assert score["model"] == cfg.model_score and score["prompt"] == llm._version(llm.score_prompt())
    assert score["answer"]["score"] == 4 and score["result"]["n"] == 4, score
    assert good["reply"] == {"model": cfg.model_reply, "prompt": llm._version(llm.reply_prompt()),
                             "text": "Hi! Fixed price first."}, good["reply"]
    assert good["card"] == {"topics": 1, "dms": 1}, good["card"]
    assert mute["score"] == {"model": None, "prompt": None, "answer": None, "result": None}, \
        "asked and never answered: said so, not left out"
    assert mute["reply"]["text"] is None and mute["card"] == {"topics": 1, "dms": 1}, \
        "the card went out without either"
    kept = dict(store.conn().execute("SELECT version, text FROM prompts").fetchall())
    for name, text in llm.prompts().items():
        assert kept.get(llm._version(text)) == text, f"the {name} prompt's text is kept"
    assert llm.PROMPTS["classify"] in kept and llm.PROMPTS["parse"] in kept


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


# Pairs of posts that dedup has to fold into one card or keep apart, each the
# shape of a pair from the week of 4–10 October, written anew: the real ones
# are people's messages. `same` is the truth, one order or two; `folds` is what
# the bot does with the pair, and `how` names the pass that folds it:
# "collapse" for the text hash before stage 2, "hash" for the same hash after
# it (where a vacancy is matched, since it skips the first), "fuzzy" for the
# match on what stage 2 made of the post, "title" and "text" for the same
# author's post again (dedup.same_author). Where `same` and `folds` disagree
# the case is a known miss, not a target the check sets: one order on two
# cards the bot does not catch, or two orders on one card.
#
# A change to dedup is meant to flip `folds` on the cases it fixes and on no
# others. A case of two orders that is kept apart must stay apart: that
# fold leaves the second order as one more link on the first one's card, with
# nothing on the card about it, where a missed repost costs one more card.
# The cases of two orders whose posts share a header, a boilerplate, a footer
# or a title are what the rules that read the posts' own text are held to.
# `card`, where it is given, is the tier the first card ends with: the tier
# decides where a card goes, and only a copy that takes the card over moves it.
DEDUP_BOOKING = (
    "Looking for a dev to build a booking site for a physio clinic",
    ("We run two physio clinics and book everything by phone. Need a small site where"
     " patients pick a therapist, a slot and pay a deposit online; staff see the day in"
     " a calendar. Happy with WordPress or something custom. Budget around $2k, would"
     " like it live within a month."),
)
DEDUP_BOOKING_ANSWER = {
    "title": "Сайт онлайн-записи для физиоклиники", "stack": ["WordPress"],
    "description": "Сайт для двух клиник физиотерапии: выбор специалиста и времени,"
                   " предоплата онлайн, календарь записей для персонала. Бюджет около $2000,"
                   " срок месяц.",
}
# What stage 2 makes of the same order when all it is shown is the title.
DEDUP_BOOKING_TITLE_ANSWER = {
    "title": "Сайт записи для физиоклиники", "stack": [],
    "description": "Нужен разработчик сайта онлайн-записи для физиотерапевтической клиники.",
}
DEDUP_VACANCY = """#вакансия #аналитик #удаленно
Условия
- Занятость: полная
- Локация: РФ, РБ
- График: по МСК ±2 часа
Позиция: аналитик данных (CRM-кампании)
Проект: сеть магазинов бытовой техники, команда маркетинговой аналитики.
Требования
- Опыт аналитики CRM-кампаний от 2 лет
- SQL на уровне оконных функций и CTE
- Python: pandas, построение отчётов
- Опыт A/B-тестов и оценки эффекта кампаний
Задачи
- Анализ триггерных рассылок и пилотов
- Подготовка требований к доработкам CRM
- Регулярная отчётность для бизнеса
Оформление по ТК, ДМС, белая зарплата до 260 000 ₽.
Резюме: @hr_example_ru"""
DEDUP_VACANCY_ANSWER = {
    "title": "Аналитик данных CRM-кампаний", "stack": ["SQL", "Python", "pandas"],
    "description": "Сеть магазинов бытовой техники ищет аналитика данных в команду"
                   " маркетинговой аналитики: анализ триггерных рассылок и пилотов, требования"
                   " к доработкам CRM, регулярная отчётность. Нужны SQL с оконными функциями,"
                   " Python и pandas, опыт A/B-тестов. Удалённо по РФ и РБ, до 260 000 ₽.",
}
DEDUP_BOILERPLATE = (
    "This week 140 engineers got intro calls through our matching service, including"
    " offers at fintech and health startups. Every company below pays a posted salary"
    " band, interviews in under three weeks and does not ask for take-home tasks. You"
    " fill one profile, we send it only to the companies you pick, and you hear back"
    " within five working days."
)
DEDUP_FOOTER = (
    "\n\n➖➖➖\n📌 Разместить заказ: @orders_admin\n💬 Чат фрилансеров: @freelance_chat"
    "\n🔔 Подпишись, чтобы не пропустить новые заказы\n⭐ Отзывы о канале: @orders_reviews"
    "\n📈 Реклама в канале: @orders_ads"
)
DEDUP_ABOUT = (
    "Brightloop | Contract | Remote (EU)\n\nBrightloop (https://brightloop.example) builds"
    " route planning for regional delivery fleets. We are 14 people, profitable, and fully"
    " remote across EU time zones. We hire contractors for well-scoped projects of two to"
    " four months, paid weekly, with a single point of contact on our side. Apply with a"
    " short note and links to past work: https://brightloop.example/careers"
)
DEDUP_LEVELS = {
    level: DEDUP_VACANCY.replace("аналитик данных (CRM-кампании)",
                                 f"{level}-аналитик данных (CRM-кампании)")
    .replace("от 2 лет", f"от {years} лет").replace("до 260 000 ₽", f"до {pay} ₽")
    for level, years, pay in (("middle", 2, "260 000"), ("senior", 5, "380 000"))
}
DEDUP_SHOPIFY = (
    "We sell handmade candles on WooCommerce, 400 products and 3 years of orders. Need"
    " everything moved to Shopify with redirects so we keep our search traffic, plus our"
    " subscription box rebuilt. Fixed price preferred, and we would like it done before"
    " the holiday season starts in November."
)
DEDUP_FRONTEND = """#вакансия #frontend #удаленно
Ищем frontend-разработчика ({fw}) в продуктовую команду онлайн-школы.
Задачи
- Разработка личного кабинета ученика и панели преподавателя
- Перенос старых страниц на новый дизайн
- Код-ревью и работа с дизайнерами
Требования
- Коммерческий опыт с {fw} от 3 лет
- Опыт с {extra}
- REST API и WebSocket
Условия: удалённо, оформление по ТК, зарплата до 250 000 ₽.
Резюме: @hr_maria"""
DEDUP_PAYMENTS = (
    "We are a payments startup building reconciliation tools for marketplaces. You will work"
    " on our Python services: Django, Celery, Postgres, and a fair amount of data plumbing"
    " between bank feeds and our ledger. Fully remote within US time zones, async-first, a"
    " four-day work week in summer. Apply with a GitHub link or a few lines about something"
    " you built."
)
# What a group's bot adds under every order it posts for somebody.
DEDUP_RULES = (
    "\n\n— — —\nПравила биржи: заказчик публикует задачу бесплатно, исполнитель пишет"
    " заказчику напрямую и сам договаривается о сроках и оплате. Предоплата не больше трети,"
    " остальное после сдачи работы. Споры решает модератор чата, жалобы отправляйте боту"
    " с номером заказа и скриншотами переписки. Запрещено публиковать один заказ чаще раза"
    " в сутки, рекламу курсов, вакансии в штат и просьбы сделать работу бесплатно. Нарушители"
    " получают бан без предупреждения. Чат исполнителей, отзывы о заказчиках и правила"
    " оформления заказа лежат в закреплённом сообщении, читайте их до того, как писать"
    " заказчику."
)
DEDUP_AGENCY = (
    "Northwind Talent is hiring a backend engineer for a fintech client: Go services,"
    " PostgreSQL and Kafka, on-call one week in eight. Fully remote across Europe, a"
    " contract of six months with a likely extension, paid monthly in euros. The team is"
    " small and ships weekly; you would own two services end to end. Apply here: "
)
DEDUP_CAFE = (
    "Сеть кофеен «Зерно» ищет разработчика мобильного приложения: меню, предзаказ к"
    " времени, бонусная программа и пуш-уведомления об акциях. Есть дизайн в Figma и"
    " бэкенд на Django, нужно приложение под iOS и Android на Flutter и связь с нашим"
    " API. Работаем по договору, оплата этапами после сдачи каждого экрана. Пишите"
    " @zerno_dev, расскажите о похожих проектах."
)


def _copy(source: str, author: str, text: str, answer: dict, after: int = 0,
          tier: str = "a", title_only: bool = False, client: str | None = None,
          author_id: str | None = "") -> dict:
    """One post of a dedup case: where, by whom, `after` seconds past the one
    before it, and what stage 2 answers for it, `client` included. The author's
    id is the handle unless given; None is a channel's own post or an anonymous
    admin, which have none."""
    if author_id == "":
        author_id = author.removeprefix("@").removeprefix("u/").lower()
    return {"source": source, "author": author, "text": text, "answer": answer,
            "after": after, "tier": tier, "title_only": title_only, "client": client,
            "author_id": author_id}


DEDUP_CASES = [
    # One order on one card: whatever changes, these stay so.
    {"name": "the same message in another chat an hour later",
     "same": True, "folds": True, "how": "collapse",
     "copies": [_copy(f"telegram:-100{n}", "@nails_studio", after=3600 * (n - 1),
                      text="Нужен бот записи в студию маникюра: aiogram, оплата ЮKassa,"
                           " напоминание за день. Бюджет 35 000 ₽, срок две недели.",
                      answer={"title": "Бот записи для студии маникюра",
                              "stack": ["aiogram", "ЮKassa"],
                              "description": "Бот записи с оплатой и напоминаниями."})
                for n in (1, 2)]},
    {"name": "a short order reworded by its client",
     "same": True, "folds": True, "how": "fuzzy",
     "copies": [
         _copy("reddit:forhire", "u/cafe_owner",
               "[Hiring] Need a Telegram bot for coffee pre-orders\n\nCustomers order and pay"
               " in the bot, the barista gets a ping. $600.",
               {"title": "Telegram-бот предзаказа кофе", "stack": ["Telegram Bot API"],
                "description": "Бот для предзаказа и оплаты кофе, уведомление бариста."}),
         _copy("reddit:slavelabour", "u/cafe_owner",
               "[Task] Telegram bot for ordering coffee ahead\n\nGuests pre-order and pay inside"
               " the bot; barista is notified. Paying $600.",
               {"title": "Telegram-бот для предзаказа кофе", "stack": ["Telegram Bot API"],
                "description": "Бот для предзаказа и оплаты кофе, бариста получает уведомление."},
               after=1200)]},
    # Forwarded into another chat, where the reader names whoever forwarded it.
    {"name": "a short order forwarded by someone else",
     "same": True, "folds": True, "how": "collapse",
     "copies": [
         _copy("telegram:-1010", "@lena_cakes",
               "Нужен лендинг для кондитерской, бюджет 20 000 ₽, пишите @lena_cakes",
               {"title": "Лендинг для кондитерской", "stack": [],
                "description": "Одностраничный сайт для кондитерской, бюджет 20 000 ₽."},
               client="@lena_cakes"),
         _copy("telegram:-1011", "@chat_helper",
               "Нужен лендинг для кондитерской, бюджет 20 000 ₽, пишите @lena_cakes",
               {"title": "Лендинг для кондитерской", "stack": [],
                "description": "Одностраничный сайт для кондитерской, бюджет 20 000 ₽."},
               after=2400, client="@lena_cakes")]},
    # The guards read numbers, links and dates as what they say, not as they
    # are written: a repost that writes them another way is the same order.
    {"name": "a repost that writes its budget another way",
     "same": True, "folds": True, "how": "fuzzy",
     "copies": [
         _copy("telegram:-1021", "@barber_kirill",
               "Нужен телеграм-бот для записи в барбершоп: выбор мастера, слоты, напоминания."
               " Бюджет 15000 руб, пишите @barber_kirill",
               {"title": "Telegram-бот записи в барбершоп", "stack": ["Telegram Bot API"],
                "description": "Бот записи к мастерам барбершопа со слотами и напоминаниями,"
                               " бюджет 15 000 ₽."}, client="@barber_kirill"),
         _copy("telegram:-1022", "@barber_kirill",
               "Нужен телеграм-бот для записи в барбершоп: выбор мастера, свободные слоты и"
               " напоминания. Бюджет 15 000 ₽, пишите @barber_kirill",
               {"title": "Telegram-бот записи в барбершоп", "stack": ["Telegram Bot API"],
                "description": "Бот записи к мастерам барбершопа: свободные слоты и"
                               " напоминания, бюджет 15 000 ₽."}, after=1800,
               client="@barber_kirill")]},
    {"name": "a repost whose link lost its www",
     "same": True, "folds": True, "how": "fuzzy",
     "copies": [
         _copy("telegram:-1023", "@bakery_lane",
               "Ищу разработчика: доработать сайт пекарни https://www.bakery-lane.example —"
               " добавить онлайн-заказ тортов и оплату картой. Пишите @bakery_lane",
               {"title": "Онлайн-заказ тортов на сайте пекарни", "stack": [],
                "description": "Добавить на сайт пекарни онлайн-заказ тортов и оплату"
                               " картой."}, client="@bakery_lane"),
         _copy("telegram:-1024", "@bakery_lane",
               "Ищу разработчика доработать сайт пекарни (https://bakery-lane.example):"
               " онлайн-заказ тортов и оплата картой. Пишите @bakery_lane",
               {"title": "Онлайн-заказ тортов на сайте пекарни", "stack": [],
                "description": "Доработать сайт пекарни: онлайн-заказ тортов и оплата"
                               " картой."}, after=2400, client="@bakery_lane")]},
    {"name": "a repost bumped the next morning with that day's date",
     "same": True, "folds": True, "how": "fuzzy",
     "copies": [
         _copy("telegram:-1025", "@ozon_seller",
               "Актуально на 12.10: нужен скрипт выгрузки заказов из Ozon в Google Таблицы,"
               " оплата после сдачи, пишите @ozon_seller",
               {"title": "Выгрузка заказов Ozon в Google Таблицы", "stack": ["Google Sheets"],
                "description": "Скрипт выгрузки заказов из Ozon в Google Таблицы."},
               client="@ozon_seller"),
         _copy("telegram:-1025", "@ozon_seller",
               "Актуально на 13.10: нужен скрипт выгрузки заказов из Ozon в Google Таблицы,"
               " оплата после сдачи, пишите @ozon_seller",
               {"title": "Выгрузка заказов Ozon в Google Таблицы", "stack": ["Google Sheets"],
                "description": "Скрипт выгрузки заказов из Ozon в Google Таблицы."},
               after=20 * 3600, client="@ozon_seller")]},
    # The first copy has nothing stage 2 can quote as a deliverable, so its card
    # went to private chats alone. The full copy takes the card over: it is drawn
    # again from that copy, and goes to the orders' topic as well.
    {"name": "an order read as doubtful first, then posted in full",
     "same": True, "folds": True, "how": "fuzzy", "card": "a",
     "copies": [
         _copy("telegram:-1009", "@coffee_point",
               "Кто сделает телеграм-бота для кофейни? Предзаказ и оплата, подробности в лс",
               {"title": "Telegram-бот предзаказа для кофейни", "stack": ["Telegram Bot API"],
                "description": "Бот для предзаказа и оплаты в кофейне."}, tier="b"),
         _copy("telegram:-1009", "@coffee_point",
               "Нужен телеграм-бот для кофейни: гость выбирает напитки, платит в боте, бариста"
               " получает уведомление о заказе. Бюджет 40 000 ₽, пишите @coffee_point",
               {"title": "Telegram-бот предзаказа кофе", "stack": ["Telegram Bot API"],
                "description": "Бот для предзаказа и оплаты кофе, бариста получает уведомление"
                               " о заказе. Бюджет 40 000 ₽."}, after=1800)]},
    {"name": "a Reddit crosspost that is only the title, after the post",
     "same": True, "folds": True, "how": "title",
     "copies": [
         _copy("reddit:forhire", "u/physio_two", "\n\n".join(DEDUP_BOOKING),
               DEDUP_BOOKING_ANSWER),
         _copy("reddit:webdevjobs", "u/physio_two", DEDUP_BOOKING[0],
               DEDUP_BOOKING_TITLE_ANSWER, after=120)]},
    # The usual order of the two: the crosspost reaches its feed first. The card
    # it made has nothing but the title on it, and nothing stage 2 can quote as a
    # deliverable, so it went to private chats alone. The post with a body takes
    # it over.
    {"name": "a Reddit crosspost that is only the title, before the post",
     "same": True, "folds": True, "how": "title", "card": "a",
     "copies": [
         _copy("reddit:webdevjobs", "u/physio_three", DEDUP_BOOKING[0],
               DEDUP_BOOKING_TITLE_ANSWER, tier="b"),
         _copy("reddit:forhire", "u/physio_three", "\n\n".join(DEDUP_BOOKING),
               DEDUP_BOOKING_ANSWER, after=120)]},
    # A title alone reads as a vacancy as often as not. The crosspost goes into
    # the post's card across the vacancies' line: the post says what the work is.
    {"name": "a bare-title crosspost read as a vacancy, the post as an order",
     "same": True, "folds": True, "how": "title",
     "copies": [
         _copy("reddit:forhire", "u/physio_four", "\n\n".join(DEDUP_BOOKING),
               DEDUP_BOOKING_ANSWER),
         _copy("reddit:jobs", "u/physio_four", DEDUP_BOOKING[0], DEDUP_BOOKING_TITLE_ANSWER,
               after=60, tier="v")]},
    {"name": "one post in two subreddits under two titles",
     "same": True, "folds": True, "how": "text",
     "copies": [
         _copy("reddit:forhire", "u/shop_mover",
               "[Hiring] Shopify developer for a store migration\n\n" + DEDUP_SHOPIFY,
               {"title": "Перенос магазина с WooCommerce на Shopify",
                "stack": ["Shopify", "WooCommerce"],
                "description": "Перенести 400 товаров и историю заказов на Shopify с"
                               " редиректами, пересобрать подписку."}),
         _copy("reddit:shopifyjobs", "u/shop_mover",
               "Shopify dev wanted — migrate a WooCommerce store ($30/hr)\n\n" + DEDUP_SHOPIFY,
               {"title": "Миграция интернет-магазина свечей на Shopify", "stack": ["Shopify"],
                "description": "Миграция магазина (400 товаров, заказы за 3 года) с WooCommerce"
                               " на Shopify, сохранить SEO-трафик."}, after=300)]},
    {"name": "a vacancy deleted and posted again with one line changed",
     "same": True, "folds": True, "how": "text",
     "copies": [
         _copy("telegram:-1006", "@hr_retail", DEDUP_VACANCY,
               {"title": "Аналитик данных CRM-кампаний", "stack": ["SQL", "Python"],
                "description": "Аналитика CRM-кампаний сети магазинов: SQL, pandas,"
                               " A/B-тесты."}, tier="v"),
         _copy("telegram:-1006", "@hr_retail",
               DEDUP_VACANCY.replace("- Опыт A/B-тестов и оценки эффекта кампаний",
                                     "Желательно: опыт A/B-тестов"),
               {"title": "Аналитик данных (CRM)", "stack": ["SQL", "Python", "pandas"],
                "description": "Удалённая вакансия аналитика CRM-рассылок для ритейла,"
                               " до 260 000 ₽."}, after=60, tier="v")]},
    # Two orders on two cards. Each is what a looser rule folds first.
    {"name": "a job board's template, two roles at one company",
     "same": False, "folds": False,
     "copies": [
         _copy("telegram:-1003", "@board_feed",
               "💼 Data Platform Engineer\n🏛️ at Zentrica Labs\n🌍 Remote\n🕑 Applications"
               " close in 20 days\n✅ Apply → https://jobs.example/k3j9x\nOr forward to a friend!",
               {"title": "Вакансия: Data Platform Engineer", "stack": [],
                "description": "Компания Zentrica Labs ищет инженера платформы данных для"
                               " удалённой работы: построение хранилища и пайплайнов, приём"
                               " заявок ещё 20 дней."}, tier="v"),
         _copy("telegram:-1003", "@board_feed",
               "💼 Senior SRE Engineer\n🏛️ at Zentrica Labs\n🌍 Remote\n🕑 Applications close"
               " in 20 days\n✅ Apply → https://jobs.example/p8q2m\nOr forward to a friend!",
               {"title": "Старший SRE-инженер", "stack": [],
                "description": "Zentrica Labs ищет опытного SRE для удалённой работы:"
                               " надёжность продакшена, дежурства и автоматизация"
                               " инфраструктуры."}, after=5400, tier="v")]},
    {"name": "one recruiter's long boilerplate around two different roles",
     "same": False, "folds": False,
     "copies": [
         _copy("reddit:techjobs", "u/matchboard_hq",
               "[HIRING] Platform Engineers | Remote US | $160K-210K\n\n" + DEDUP_BOILERPLATE
               + "\n\nPlatform Engineer at Lumora: Kubernetes, Terraform, on-call one week in"
               " six. Apply: https://match.example/lumora-platform",
               {"title": "Platform Engineer в Lumora", "stack": ["Kubernetes", "Terraform"],
                "description": "Удалённая вакансия Platform Engineer в Lumora, $160K-210K."},
               tier="v"),
         _copy("reddit:techjobs", "u/matchboard_hq",
               "[HIRING] Data Engineers | Remote US | $140K-190K\n\n" + DEDUP_BOILERPLATE
               + "\n\nData Engineer at Quillby: Spark, dbt, Airflow, a warehouse of 40 TB."
               " Apply: https://match.example/quillby-data",
               {"title": "Data Engineer в Quillby", "stack": ["Spark", "dbt", "Airflow"],
                "description": "Удалённая вакансия Data Engineer в Quillby, $140K-190K."},
               after=600, tier="v")]},
    {"name": "a channel's template over two vacancies of one company",
     "same": False, "folds": False,
     "copies": [
         _copy("telegram:-1004", "@it_vacancies_ru", DEDUP_VACANCY, DEDUP_VACANCY_ANSWER, tier="v"),
         _copy("telegram:-1004", "@it_vacancies_ru",
               DEDUP_VACANCY.replace("аналитик данных (CRM-кампании)", "аналитик хранилища (DWH)")
               .replace("- Опыт аналитики CRM-кампаний от 2 лет",
                        "- Опыт проектирования витрин от 2 лет")
               .replace("- Опыт A/B-тестов и оценки эффекта кампаний",
                        "- Greenplum или ClickHouse")
               .replace("- Анализ триггерных рассылок и пилотов",
                        "- Описание и моделирование витрин"),
               {"title": "Аналитик хранилища данных (DWH)",
                "stack": ["SQL", "Greenplum", "ClickHouse"],
                "description": "Сеть магазинов бытовой техники ищет аналитика хранилища данных"
                               " в команду маркетинговой аналитики: проектирование и описание"
                               " витрин, моделирование данных, регулярная отчётность. Нужны SQL"
                               " с оконными функциями, Greenplum или ClickHouse, Python."
                               " Удалённо по РФ и РБ, до 260 000 ₽."}, after=60, tier="v")]},
    {"name": "two posters, a title that says nothing",
     "same": False, "folds": False,
     "copies": [
         _copy("reddit:forhire", "u/dealer_mike",
               "Hiring\n\nI run a used car lot and need our 50 listings pushed from our dealer"
               " system to Facebook Marketplace automatically. Paying per hour.",
               {"title": "Выгрузка объявлений автосалона в Facebook", "stack": [],
                "description": "Автоматическая выгрузка 50 объявлений из дилерской системы"
                               " в Facebook Marketplace."}),
         _copy("reddit:forhire", "u/secbench",
               "Hiring\n\nWe pay security engineers to write test cases for an AI security"
               " benchmark, remote, flexible hours.",
               {"title": "Тест-кейсы для бенчмарка безопасности ИИ", "stack": [],
                "description": "Написание тест-кейсов для бенчмарка безопасности ИИ."},
               after=7200)]},
    # Then a bare crosspost of that title: two cards would take it, so it goes
    # into neither and makes its own.
    {"name": "one recruiter, one title, two clients",
     "same": False, "folds": False,
     "copies": [
         _copy("reddit:pythonjobs", "u/agency_recruit",
               "[Hiring] Python Developer\n\nClient one: a scraping pipeline for 300 retail"
               " sites, Playwright and Postgres, about six weeks of work.",
               {"title": "Python: парсинг 300 магазинов",
                "stack": ["Python", "Playwright", "PostgreSQL"],
                "description": "Пайплайн парсинга 300 сайтов магазинов на Playwright и"
                               " Postgres."}),
         _copy("reddit:pythonjobs", "u/agency_recruit",
               "[Hiring] Python Developer\n\nClient two: a Django CRM for a dental chain,"
               " appointments and invoices, three months.",
               {"title": "Python: CRM на Django для стоматологий", "stack": ["Python", "Django"],
                "description": "CRM на Django для сети стоматологий: записи и счета."},
               after=1800),
         _copy("reddit:remotepython", "u/agency_recruit", "[Hiring] Python Developer",
               {"title": "Python-разработчик", "stack": ["Python"], "description": ""},
               after=600)]},
    # Stage 2 guesses the same task for both from the title alone, so only the
    # rule that a title-only listing folds by its text keeps them apart.
    {"name": "one role at two employers, a listing that is only a title",
     "same": False, "folds": False,
     "copies": [
         _copy("mail:li:1", "Acme Widgets",
               "Contract Python Developer\nAcme Widgets\nBerlin, Germany",
               {"title": "Python-разработчик на контракт", "stack": ["Python"],
                "description": "Контракт для Python-разработчика в Германии."}, title_only=True,
               author_id="li/acme widgets"),
         _copy("mail:li:1", "Beta Gears",
               "Contract Python Developer\nBeta Gears\nMunich, Germany",
               {"title": "Python-разработчик на контракт", "stack": ["Python"],
                "description": "Контракт для Python-разработчика в Германии."},
               after=300, title_only=True, author_id="li/beta gears")]},
    {"name": "one company's two contract roles in one Hacker News thread",
     "same": False, "folds": False,
     "copies": [
         _copy("hn:freelancer", "brightloop_ops",
               DEDUP_ABOUT + "\n\nContract Rust engineer: speed up our route solver and move"
               " its hot paths from Python to Rust with PyO3.",
               {"title": "Rust: ускорить планировщик маршрутов",
                "stack": ["Rust", "Python", "PyO3"],
                "description": "Контракт на 2–4 месяца: ускорить планировщик маршрутов и"
                               " перенести горячие участки с Python на Rust через PyO3."}),
         _copy("hn:freelancer", "brightloop_ops",
               DEDUP_ABOUT + "\n\nContract data engineer: move our nightly batch from cron"
               " scripts to Dagster, with tests and alerts.",
               {"title": "Перенос ночной обработки данных на Dagster",
                "stack": ["Python", "Dagster"],
                "description": "Контракт на 2–4 месяца: перенести ночные пакетные задачи с cron"
                               " на Dagster, добавить тесты и оповещения."}, after=600)]},
    # A channel's own posts carry no author id, and every one of them ends with
    # the channel's footer.
    {"name": "one channel's two orders under its footer",
     "same": False, "folds": False,
     "copies": [
         _copy("telegram:-1014", "@freelance_orders_ru",
               "Нужен парсер Авито по выдаче недвижимости в Google Таблицы, бюджет 10 000 ₽,"
               " пишите @realty_ivan" + DEDUP_FOOTER,
               {"title": "Парсер Авито в Google Таблицы", "stack": ["Python", "Google Sheets"],
                "description": "Парсер объявлений недвижимости с Авито с выгрузкой в Google"
                               " Таблицы, бюджет 10 000 ₽."}, client="@realty_ivan",
               author_id=None),
         _copy("telegram:-1014", "@freelance_orders_ru",
               "Сделать сайт-визитку для автосервиса на Tilda, бюджет 15 000 ₽, пишите"
               " @auto_service_spb" + DEDUP_FOOTER,
               {"title": "Сайт-визитка автосервиса на Tilda", "stack": ["Tilda"],
                "description": "Сайт-визитка для автосервиса на Tilda, бюджет 15 000 ₽."},
               after=1200, client="@auto_service_spb", author_id=None)]},
    # Only the window keeps these apart: the same client and template, the next
    # piece of work a day and a half later. An hour apart they are folded (see
    # the case of two tasks below).
    {"name": "a regular client's next task on the same template",
     "same": False, "folds": False,
     "copies": [
         _copy("telegram:-1013", "@tilda_store",
               "Нужна доработка магазина на Tilda: добавить раздел «Акции» и фильтр по размеру."
               " Бюджет 6 000 ₽, срок 2 дня. Пишите @tilda_store",
               {"title": "Доработка магазина на Tilda: раздел акций и фильтр", "stack": ["Tilda"],
                "description": "Добавить в магазин на Tilda раздел «Акции» и фильтр по размеру,"
                               " бюджет 6 000 ₽, срок 2 дня."}, client="@tilda_store"),
         _copy("telegram:-1013", "@tilda_store",
               "Нужна доработка магазина на Tilda: добавить раздел «Новинки» и сортировку по"
               " цене. Бюджет 6 000 ₽, срок 2 дня. Пишите @tilda_store",
               {"title": "Доработка магазина на Tilda: раздел новинок и сортировка",
                "stack": ["Tilda"],
                "description": "Добавить в магазин на Tilda раздел «Новинки» и сортировку по цене,"
                               " бюджет 6 000 ₽, срок 2 дня."}, after=30 * 3600,
               client="@tilda_store")]},
    # Words that name no contact fold only into their own author's card.
    {"name": "two posters, one bare title",
     "same": False, "folds": False,
     "copies": [
         _copy("reddit:devjobs", "u/alpha_talent", "[Hiring] Backend Engineer",
               {"title": "Backend Engineer", "stack": [], "description": ""}, tier="v"),
         _copy("reddit:remotework", "u/beta_recruits", "[Hiring] Backend Engineer",
               {"title": "Backend Engineer", "stack": [], "description": ""},
               after=3600, tier="v")]},
    # Two stacks with nothing in common, and two rates.
    {"name": "one poster's short template, two stacks",
     "same": False, "folds": False,
     "copies": [
         _copy("telegram:-1005", "@hr_anna",
               "Нужен Python-разработчик на проект, удалённо, 200 000 ₽, пишите @hr_anna",
               {"title": "Python-разработчик на проект", "stack": ["Python"],
                "description": "Проектная работа для Python-разработчика, удалённо,"
                               " 200 000 ₽."}),
         _copy("telegram:-1005", "@hr_anna",
               "Нужен Go-разработчик на проект, удалённо, 250 000 ₽, пишите @hr_anna",
               {"title": "Go-разработчик на проект", "stack": ["Go"],
                "description": "Проектная работа для Go-разработчика, удалённо, 250 000 ₽."},
               after=900)]},
    # Two roles at one employer, told apart by the years and the salary.
    {"name": "one recruiter's template, a middle and a senior role",
     "same": False, "folds": False,
     "copies": [
         _copy("telegram:-1016", "@hr_people", DEDUP_LEVELS["middle"],
               dict(DEDUP_VACANCY_ANSWER, title="Middle-аналитик данных CRM-кампаний"),
               tier="v", client="@hr_example_ru"),
         _copy("telegram:-1016", "@hr_people", DEDUP_LEVELS["senior"],
               dict(DEDUP_VACANCY_ANSWER, title="Senior-аналитик данных CRM-кампаний",
                    description=DEDUP_VACANCY_ANSWER["description"]
                    .replace("Нужны SQL", "Опыт от 5 лет, нужны SQL")
                    .replace("до 260 000 ₽", "до 380 000 ₽")),
               after=300, tier="v", client="@hr_example_ru")]},
    # A freelance exchange's feed: one title for two projects, told apart by the
    # link and the budget.
    {"name": "an exchange feed's two projects under one generic title",
     "same": False, "folds": False,
     "copies": [
         _copy("telegram:-1012", "@freelance_feed",
               "Доработка сайта на WordPress\nБюджет: 15 000 ₽\n"
               "https://freelance.example/projects/5512345",
               {"title": "Доработка сайта на WordPress", "stack": ["WordPress"],
                "description": "Доработка существующего сайта на WordPress, бюджет 15 000 ₽."},
               author_id=None),
         _copy("telegram:-1012", "@freelance_feed",
               "Доработка сайта на WordPress\nБюджет: 8 000 ₽\n"
               "https://freelance.example/projects/5512399",
               {"title": "Доработка сайта на WordPress", "stack": ["WordPress"],
                "description": "Доработка существующего сайта на WordPress, бюджет 8 000 ₽."},
               after=900, author_id=None)]},
    # One author's long template, two roles: nothing but the framework and its
    # libraries apart, and stage 2's two stacks share nothing.
    {"name": "one recruiter's long template, a React and a Vue role",
     "same": False, "folds": False,
     "copies": [
         _copy("telegram:-1026", "@hr_maria",
               DEDUP_FRONTEND.format(fw="React", extra="Redux и React Router"),
               {"title": "Frontend-разработчик (React) в онлайн-школу",
                "stack": ["React", "Redux"],
                "description": "Онлайн-школа ищет frontend-разработчика: личный кабинет"
                               " ученика, панель преподавателя, перенос страниц на новый"
                               " дизайн. Удалённо, до 250 000 ₽."}, tier="v"),
         _copy("telegram:-1026", "@hr_maria",
               DEDUP_FRONTEND.format(fw="Vue", extra="Pinia и Vue Router"),
               {"title": "Frontend-разработчик (Vue) в онлайн-школу", "stack": ["Vue", "Pinia"],
                "description": "Онлайн-школа ищет frontend-разработчика: личный кабинет"
                               " ученика, панель преподавателя, перенос страниц на новый"
                               " дизайн. Удалённо, до 250 000 ₽."}, after=600, tier="v")]},
    # One body under two titles, which is all a crosspost changes; the titles
    # name two roles and two salaries.
    {"name": "one Reddit account, one body under a junior and a staff title",
     "same": False, "folds": False,
     "copies": [
         _copy("reddit:pythonjobs", "u/dispatch_hr",
               "[Hiring] Junior Python developer, $70,000\n\n" + DEDUP_PAYMENTS,
               {"title": "Junior Python-разработчик в платёжный стартап",
                "stack": ["Python", "Django", "Celery", "PostgreSQL"],
                "description": "Платёжный стартап ищет junior Python-разработчика: сервисы на"
                               " Django и Celery, сверка банковских выписок. Удалённо, $70 000."},
               tier="v"),
         _copy("reddit:remotepython", "u/dispatch_hr",
               "[Hiring] Staff Python developer, $190,000\n\n" + DEDUP_PAYMENTS,
               {"title": "Staff Python-разработчик в платёжный стартап",
                "stack": ["Python", "Django", "Celery", "PostgreSQL"],
                "description": "Платёжный стартап ищет staff Python-разработчика: сервисы на"
                               " Django и Celery, сверка банковских выписок. Удалённо,"
                               " $190 000."}, after=300, tier="v")]},
    # A group's bot posts orders for people under its rules, which are most of
    # each post: alike by the rules, and nothing alike in what is ordered.
    {"name": "a group bot's two orders above one long footer",
     "same": False, "folds": False,
     "copies": [
         _copy("telegram:-1019", "@birzha_helper_bot",
               "Заказ: сайт студии йоги с записью на занятия. Контакт: @yoga_lena" + DEDUP_RULES,
               {"title": "Сайт студии йоги с записью", "stack": [],
                "description": "Сайт для студии йоги с расписанием и записью на занятия."},
               client="@yoga_lena"),
         _copy("telegram:-1019", "@birzha_helper_bot",
               "Заказ: отчёты по продажам из 1С для магазина. Контакт: @shop_oleg" + DEDUP_RULES,
               {"title": "Автоматизация отчётов по продажам из 1С", "stack": ["1С"],
                "description": "Автоматические отчёты по продажам из 1С для магазина"
                               " одежды."}, after=1800, client="@shop_oleg")]},
    # An exchange's feed names its projects by the id in the link's query.
    {"name": "an exchange feed's two projects, only the link's id apart",
     "same": False, "folds": False,
     "copies": [
         _copy("telegram:-1020", "@freelance_feed_two",
               "Новый проект: доработка сайта на WordPress\n"
               "https://freelance.example/project?p=k3j9x",
               {"title": "Доработка сайта на WordPress", "stack": ["WordPress"],
                "description": "Доработка существующего сайта на WordPress."}, author_id=None),
         _copy("telegram:-1020", "@freelance_feed_two",
               "Новый проект: доработка сайта на WordPress\n"
               "https://freelance.example/project?p=p8q2m",
               {"title": "Доработка сайта на WordPress", "stack": ["WordPress"],
                "description": "Доработка существующего сайта на WordPress."},
               after=900, author_id=None)]},
    # An agency's two openings, one text: the link to apply is the role.
    {"name": "one agency's long post twice, two links to apply",
     "same": False, "folds": False,
     "copies": [
         _copy("telegram:-1027", "@northwind_talent",
               DEDUP_AGENCY + "https://jobs.northwind.example/apply/payments-backend",
               {"title": "Backend-инженер (Go) в финтех", "stack": ["Go", "PostgreSQL", "Kafka"],
                "description": "Контракт на 6 месяцев: сервисы на Go, PostgreSQL и Kafka,"
                               " удалённо по Европе."}),
         _copy("telegram:-1027", "@northwind_talent",
               DEDUP_AGENCY + "https://jobs.northwind.example/apply/billing-backend",
               {"title": "Backend-инженер (Go) в финтех", "stack": ["Go", "PostgreSQL", "Kafka"],
                "description": "Контракт на 6 месяцев: сервисы на Go, PostgreSQL и Kafka,"
                               " удалённо по Европе."}, after=1200)]},
    # Two orders on one card: nothing in the posts tells them apart.
    # Two roles at one employer, two lines and no number apart. The team still
    # reaches the right employer, but the card names one role of the two.
    {"name": "one recruiter's template, two roles two lines apart",
     "same": False, "folds": True, "how": "fuzzy",
     "copies": [
         _copy("telegram:-1018", "@hr_people", DEDUP_VACANCY, DEDUP_VACANCY_ANSWER, tier="v",
               client="@hr_example_ru"),
         _copy("telegram:-1018", "@hr_people",
               DEDUP_VACANCY.replace("аналитик данных (CRM-кампании)", "аналитик хранилища (DWH)")
               .replace("- Опыт аналитики CRM-кампаний от 2 лет",
                        "- Опыт проектирования витрин от 2 лет"),
               {"title": "Аналитик хранилища данных (DWH)", "stack": ["SQL", "Python", "pandas"],
                "description": "Сеть магазинов бытовой техники ищет аналитика хранилища данных в"
                               " команду маркетинговой аналитики: проектирование витрин, анализ"
                               " рассылок и пилотов, требования к доработкам CRM, регулярная"
                               " отчётность. Нужны SQL с оконными функциями, Python и pandas,"
                               " опыт A/B-тестов. Удалённо по РФ и РБ, до 260 000 ₽."},
               after=300, tier="v", client="@hr_example_ru")]},
    # One client's two tasks on one template: only what the task is tells them
    # apart.
    {"name": "one client's two tasks on one template, an hour apart",
     "same": False, "folds": True, "how": "fuzzy",
     "copies": [
         _copy("telegram:-1017", "@tilda_shop",
               "Нужна доработка магазина на Tilda: добавить раздел «Акции» и фильтр по размеру."
               " Бюджет 6 000 ₽, срок 2 дня. Пишите @tilda_shop",
               {"title": "Доработка магазина на Tilda: раздел акций и фильтр", "stack": ["Tilda"],
                "description": "Добавить в магазин на Tilda раздел «Акции» и фильтр по размеру,"
                               " бюджет 6 000 ₽, срок 2 дня."}, client="@tilda_shop"),
         _copy("telegram:-1017", "@tilda_shop",
               "Нужна доработка магазина на Tilda: добавить раздел «Новинки» и сортировку по"
               " цене. Бюджет 6 000 ₽, срок 2 дня. Пишите @tilda_shop",
               {"title": "Доработка магазина на Tilda: раздел новинок и сортировка",
                "stack": ["Tilda"],
                "description": "Добавить в магазин на Tilda раздел «Новинки» и сортировку по цене,"
                               " бюджет 6 000 ₽, срок 2 дня."}, after=3600,
               client="@tilda_shop")]},
    # A link post has no body in the feed, and the reader drops its link: the
    # one thing that tells one agency's two jobs apart.
    {"name": "one Reddit account, two link posts under one title",
     "same": False, "folds": True, "how": "collapse",
     "copies": [
         _copy("reddit:forhire", "u/staffing_desk", "[Hiring] React developer, contract",
               {"title": "React-разработчик на контракт", "stack": ["React"],
                "description": ""}),
         _copy("reddit:forhire", "u/staffing_desk", "[Hiring] React developer, contract",
               {"title": "React-разработчик на контракт", "stack": ["React"],
                "description": ""}, after=5400)]},
    # One order on two cards.
    # Stage 2 wrote two long descriptions of one vacancy, close enough to fold
    # by eye. SequenceMatcher indexes the newer of the two, and once that runs
    # to 200 characters it drops as noise every letter found in more than one
    # percent of it, here half of them: the ratio it reports for these two is
    # about half the real one.
    # Reading it right would fold two of a channel's vacancies, above.
    {"name": "a reworded repost whose parse runs past 200 characters",
     "same": True, "folds": False,
     "copies": [
         _copy("telegram:-1007", "@hr_tech", DEDUP_VACANCY, DEDUP_VACANCY_ANSWER, tier="v"),
         _copy("telegram:-1008", "@hr_tech",
               "Ищем аналитика данных (CRM) в ритейл бытовой техники, удалёнка РФ/РБ, до 260к."
               " SQL, Python/pandas, A/B. Рассылки, пилоты, отчётность. Пишите @hr_example_ru",
               {"title": "Аналитик данных (CRM)", "stack": ["SQL", "Python", "pandas"],
                "description": "Удалённая вакансия аналитика данных по CRM-кампаниям в сети"
                               " магазинов бытовой техники. Задачи: анализ триггерных рассылок"
                               " и пилотов, требования к доработкам CRM, отчётность. Требуются"
                               " SQL (оконные функции), Python, pandas, желателен опыт"
                               " A/B-тестов. До 260 000 ₽, РФ и РБ."},
               after=3600, tier="v")]},
    # Stage 2 read one copy as an order and the other as a vacancy, and a fold
    # across the line would take the repost out of its own feed.
    {"name": "one long post again, read once as an order and once as a vacancy",
     "same": True, "folds": False,
     "copies": [
         _copy("telegram:-1028", "@zerno_dev", DEDUP_CAFE,
               {"title": "Мобильное приложение для сети кофеен на Flutter",
                "stack": ["Flutter", "Django"],
                "description": "Приложение для кофеен: меню, предзаказ, бонусы и пуши; iOS и"
                               " Android на Flutter, связь с API на Django."}),
         _copy("telegram:-1028", "@zerno_dev",
               DEDUP_CAFE.replace("Работаем по договору, оплата этапами после сдачи каждого"
                                  " экрана.", "Работаем по договору, оплата этапами."),
               {"title": "Flutter-разработчик в сеть кофеен", "stack": ["Flutter", "Django"],
                "description": "Сеть кофеен ищет Flutter-разработчика для приложения: меню,"
                               " предзаказ, бонусы и пуши."}, after=3600, tier="v")]},
    # Nothing short of reading both says these are one order.
    {"name": "the same order rewritten from scratch by its author",
     "same": True, "folds": False,
     "copies": [
         _copy("reddit:forhire", "u/qr_menu",
               "Looking for a web developer – Framer site + QR tracking\n\nI need my business"
               " site built in Framer from a template I bought, plus QR codes on flyers that"
               " tell me which flyer brought each visitor.",
               {"title": "Сайт на Framer с отслеживанием QR", "stack": ["Framer"],
                "description": "Собрать сайт на Framer по шаблону и QR-коды для листовок с"
                               " аналитикой переходов."}),
         _copy("reddit:webdev", "u/qr_menu",
               "UK web developer wanted (Framer, QR analytics)\n\nHave a Framer template, want"
               " someone to finish it for my shop and wire up QR codes so I can see which"
               " leaflet each customer scanned.",
               {"title": "Доработка шаблона Framer и QR-аналитика", "stack": ["Framer"],
                "description": "Доделать сайт магазина на шаблоне Framer, связать QR-коды"
                               " листовок с аналитикой."}, after=2400)]},
]


def _dedup_case(case: dict) -> tuple[list[dict], list[int], str]:
    """Every copy of a case through the pipeline, oldest first, into a database
    of its own: a case's posts are folded into each other or into nothing.
    Returns each copy's journal row, the orders whose card was sent and the
    tier the first card ends with."""
    current = {}

    async def fake_parse(context, candidate, about=""):
        # Two copies of one text may be read differently, so the answer is
        # the copy's own, not looked up by its text.
        c = current["copy"]
        assert candidate == c["text"], (case["name"], candidate)
        reject = "vacancy" if c["tier"] == "v" else None
        return dict(c["answer"], is_order=True, reject=reject, dev_evidence=None,
                    tier=c["tier"], client=c["client"])

    rows, sent = [], []
    # The bars as they ship, whatever the shell says: the table is today's.
    settings = ("dedup_window", "dedup_ratio", "dedup_ratio_client", "dedup_overlap",
                "dedup_scan")
    saved = llm.parse, [getattr(cfg, name) for name in settings]
    llm.parse = fake_parse
    for name, value in zip(settings, (86400, 0.72, 0.6, 0.34, 600)):
        setattr(cfg, name, value)
    try:
        with other_database(":memory:"), wired(sent):
            for n, c in enumerate(case["copies"]):
                current["copy"] = c
                # The copy before was posted `after` seconds ago.
                store.conn().execute("UPDATE orders SET created_at = created_at - ?",
                                     (c["after"],))
                store.conn().commit()
                one = Post(source=c["source"], external_id=str(n), text=c["text"],
                           url=f"https://example.org/{case['name']}/{n}", author=c["author"],
                           author_id=c["author_id"], title_only=c["title_only"])
                asyncio.run(pipeline._handle(one))
                rows.append(journalled(one.source, one.external_id))
            card = json.loads(store.get_order(rows[0]["order_id"])["payload"]).get("tier")
    finally:
        llm.parse = saved[0]
        for name, value in zip(settings, saved[1]):
            setattr(cfg, name, value)
    return rows, sent, card


def test_dedup_folds_the_cases_of_the_table_as_it_says():
    """What dedup does with each pair of DEDUP_CASES. A change to dedup that
    flips a case must flip it in the table too, and a case of two orders kept
    apart is never folded by one."""
    assert len({c["name"] for c in DEDUP_CASES}) == len(DEDUP_CASES)
    # The pairs of orders folded into one card are the known ones; the table
    # takes no new one, whatever its `folds` says.
    assert {c["name"] for c in DEDUP_CASES if c["folds"] and not c["same"]} <= {
        "one recruiter's template, two roles two lines apart",
        "one client's two tasks on one template, an hour apart",
        "one Reddit account, two link posts under one title"}
    wrong = []
    for case in DEDUP_CASES:
        rows, sent, card = _dedup_case(case)
        assert rows[0]["outcome"] == "order", (case["name"], rows[0])
        assert all(r["outcome"] in ("order", "dup") for r in rows), (case["name"], rows)
        # A fold sends no card of its own; one that takes its order over sends
        # that order's card wherever it had not gone yet.
        assert set(sent) == {r["order_id"] for r in rows if r["outcome"] == "order"}, (
            case["name"], sent, rows)
        folded = [r["dup"] for r in rows[1:] if r["outcome"] == "dup"]
        if folded and not case["same"] and not case["folds"]:
            wrong.append(f"{case['name']}: two orders folded into one card, which hides the"
                         " second; that is a regression, not a change to the table")
        elif bool(folded) != case["folds"]:
            wrong.append(f"{case['name']}: {'folded' if folded else 'two cards'},"
                         f" the table says {'folded' if case['folds'] else 'two cards'}")
        elif folded:
            assert all(d["order"] == rows[0]["order_id"] for d in folded), (case["name"], rows)
            how = {"collapse" if d.get("before_stage_2") else d["how"] for d in folded}
            assert how == {case["how"]}, (case["name"], folded)
        if card != case.get("card", card):
            wrong.append(f"{case['name']}: the card ends in tier {card},"
                         f" the table says {case['card']}")
    assert not wrong, "\n".join(wrong)


def test_a_better_copy_takes_its_card_over():
    """A bare Reddit crosspost reaches its feed before the post it copies, and
    its card is a title alone, sent to private chats alone. The post with a
    body takes that card over: drawn again from it, with its draft, sent to
    the orders' topic as well, and keeping its links and its «Отписал». A
    draft the crosspost was still waiting on lands on nothing, and a third
    copy of the post, word for word, is folded before stage 2."""
    bare, full = DEDUP_BOOKING[0], "\n\n".join(DEDUP_BOOKING)
    answers = {bare: dict(DEDUP_BOOKING_TITLE_ANSWER, tier="b"),
               full: dict(DEDUP_BOOKING_ANSWER, tier="a")}

    async def fake_parse(context, candidate, about=""):
        return dict(answers[candidate], is_order=True, reject=None, dev_evidence=None,
                    client=None)

    async def fake_draft(payload, text):
        return f"черновик: {payload['title']}"

    def reddit(sub: str, n: str, text: str) -> Post:
        return Post(source=f"reddit:{sub}", external_id=n, text=text,
                    url=f"https://example.org/take-over/{n}", author="u/physio_five",
                    author_id="physio_five")

    sent, refreshed = [], []
    saved = llm.parse, cfg.reply_tiers
    llm.parse, cfg.reply_tiers = fake_parse, frozenset({"a", "b"})
    try:
        with other_database(":memory:"), wired(sent, refreshed):
            llm.draft_reply = fake_draft
            first = reddit("webdevjobs", "1", bare)
            asyncio.run(pipeline._handle(first))
            order_id = journalled(first.source, "1")["order_id"]
            crosspost = json.loads(store.get_order(order_id)["payload"])
            assert crosspost["tier"] == "b" and sent == [order_id]
            assert store.pitch(order_id, {"by": 5, "name": "Ops", "at": store.now()}) is True

            asyncio.run(pipeline._handle(reddit("forhire", "2", full)))
            took = journalled("reddit:forhire", "2")
            assert took["outcome"] == "dup" and took["dup"] == {
                "order": order_id, "how": "title", "ratio": 1.0, "took_over": True}, took
            row = store.get_order(order_id)
            card = json.loads(row["payload"])
            assert card["tier"] == "a" and card["title"] == DEDUP_BOOKING_ANSWER["title"], card
            assert card["reply"] == f"черновик: {DEDUP_BOOKING_ANSWER['title']}", card
            assert row["text"] == full and json.loads(row["links"]) == [
                first.url, "https://example.org/take-over/2"], row["links"]
            assert store.pitched(order_id)["by"] == 5, "the mark stays on the card"
            assert sent == [order_id, order_id] and order_id in refreshed, (sent, refreshed)

            # The crosspost's own draft comes back only now.
            crosspost.pop("reply")
            asyncio.run(pipeline._complete(order_id, crosspost, first))
            assert json.loads(store.get_order(order_id)["payload"]) == card, \
                "the card stays the post's"

            third = reddit("hiring", "3", full)
            asyncio.run(pipeline._handle(third))
            assert journalled(third.source, "3")["dup"] == {
                "order": order_id, "how": "hash", "ratio": 1.0, "before_stage_2": True}
    finally:
        llm.parse, cfg.reply_tiers = saved


def test_a_take_over_sends_each_card_once_and_never_for_a_worse_copy():
    """What can go wrong around a take-over. The crosspost's own card is still
    on its way when the post takes it over, and each chat gets one card all the
    same. A retry after the post's card failed draws again the copies the
    crosspost's card had reached. A bare title never takes over the post, and
    a copy read as doubtful never writes its late score over the clean one."""
    bare, full = DEDUP_BOOKING[0], "\n\n".join(DEDUP_BOOKING)
    answers = {bare: dict(DEDUP_BOOKING_TITLE_ANSWER, tier="b"),
               full: dict(DEDUP_BOOKING_ANSWER, tier="a")}
    topic, dm = -100701, 4701
    sends, redrawn, failing = [], [], set()
    gate = {}

    async def fake_parse(context, candidate, about=""):
        return dict(answers[candidate], is_order=True, reject=None, dev_evidence=None,
                    client=None)

    async def fake_score(payload, text, posted_at=0):
        if text == bare and "scored" in gate:
            # The crosspost's score comes back only once the post's card is
            # on its way, and its own card follows straight after.
            gate["scoring"].set()
            await gate["scored"].wait()
        return {"n": 4, "summary": "", "cases": [], "stale": False}

    async def fake_draft(payload, text):
        return f"черновик: {payload['title']}"

    async def fake_send(chat_id, thread_id, text, markup=None, silent=False):
        if chat_id in failing:
            failing.discard(chat_id)
            raise ConnectionError("Telegram did not answer")
        sends.append(chat_id)
        if "scored" in gate:
            gate["scored"].set()
        # Time for another send of the same card to start, if one could.
        for _ in range(20):
            await asyncio.sleep(0)
        return type("M", (), {"message_id": 100 + len(sends)})()

    async def fake_refresh(order_id, payload, links):
        redrawn.append(order_id)

    def reddit(n: str, text: str) -> Post:
        return Post(source=f"reddit:sub{n}", external_id=n, text=text,
                    url=f"https://example.org/once/{n}", author="u/physio_six",
                    author_id="physio_six")

    saved = (llm.parse, llm.score_order, llm.draft_reply, notify.deliver, notify.refresh,
             bot._send, bot._destinations, cfg.dry_run, cfg.score_tiers, cfg.reply_tiers)
    llm.parse, llm.score_order, llm.draft_reply = fake_parse, fake_score, fake_draft
    notify.deliver, notify.refresh, bot._send = bot.deliver, fake_refresh, fake_send
    bot._destinations = lambda tier="a": ([(topic, 0)] if tier == "a" else []) + [(dm, 0)]
    cfg.dry_run, cfg.score_tiers, cfg.reply_tiers = False, frozenset("ab"), frozenset("a")
    try:
        with other_database(":memory:"):
            async def side_by_side():
                gate.update(scoring=asyncio.Event(), scored=asyncio.Event())
                first = asyncio.create_task(pipeline._handle(reddit("1", bare)))
                await gate["scoring"].wait()
                await pipeline._handle(reddit("2", full))
                await first
            asyncio.run(side_by_side())
            order_id = journalled("reddit:sub1", "1")["order_id"]
            assert journalled("reddit:sub2", "2")["dup"]["took_over"] is True
            assert sorted(sends) == sorted([topic, dm]), "one card in each chat"
            assert json.loads(store.get_order(order_id)["payload"])["tier"] == "a"

        with other_database(":memory:"):
            gate.clear()
            sends.clear()
            redrawn.clear()
            asyncio.run(pipeline._handle(reddit("3", bare)))
            order_id = journalled("reddit:sub3", "3")["order_id"]
            assert sends == [dm]
            failing.add(topic)
            post = reddit("4", full)
            try:
                asyncio.run(pipeline._handle(post))
            except ConnectionError:
                pass
            else:
                raise AssertionError("the post's card failed, and the post is tried again")
            assert redrawn == [], "the private chat still has the crosspost's card"
            asyncio.run(pipeline._resume(order_id, post))
            assert sends == [dm, topic] and redrawn == [order_id], (sends, redrawn)

        with other_database(":memory:"), wired([]):
            answers[full], answers[bare] = dict(answers[full], tier="b"), dict(answers[bare],
                                                                               tier="a")
            asyncio.run(pipeline._handle(reddit("5", full)))
            asyncio.run(pipeline._handle(reddit("6", bare)))
            order_id = journalled("reddit:sub5", "5")["order_id"]
            assert journalled("reddit:sub6", "6")["dup"] == {
                "order": order_id, "how": "title", "ratio": 1.0}
            row = store.get_order(order_id)
            assert row["text"] == full and json.loads(row["payload"])["tier"] == "b"

        with other_database(":memory:"):
            doubtful = dict(DEDUP_BOOKING_ANSWER, tier="b")
            order_id = store.insert_order("n", doubtful, ["https://t.me/a/1"], "h", None, full)
            store.take_over(order_id, "n", dict(doubtful, tier="a"), "h", None, full)
            late = dict(doubtful, score={"n": 1})
            assert store.update_payload(order_id, late, text=full) is False
            card = json.loads(store.get_order(order_id)["payload"])
            assert card["tier"] == "a" and "score" not in card, card
    finally:
        (llm.parse, llm.score_order, llm.draft_reply, notify.deliver, notify.refresh,
         bot._send, bot._destinations, cfg.dry_run, cfg.score_tiers, cfg.reply_tiers) = saved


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

    now = time.time()
    rows = [{"id": f"t3_jr{i}", "title": f"[Hiring] journal {i}", "body": "x",
             "subreddit": "journalsub", "permalink": f"/r/journalsub/comments/jr{i}/x/",
             "created_utc": iso(now - age)} for i, age in ((1, reddit.MAX_AGE + 3600), (2, 60))]
    with subreddits("journalsub", at=int(now - 2 * reddit.MAX_AGE)):
        source = reddit.RedditSource()
        asyncio.run(source._poll(FakeFeed(rows), pipeline.sink))
        drain()
    row = journalled("reddit:journalsub", "jr1")
    assert (row["outcome"], row["reason"]) == ("skipped", "too_old")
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
    assert journalled("reddit:journalsub", "jr1")["reason"] == "too_old"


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
    first = dict(ORDER, role="Журнальный фаззи", stack=["fuzzyjournal", "Postgres"],
                 description="Нужно допилить REST API склада журнального теста и покрыть тестами.",
                 client="@fuzzyjournal")
    again = dict(first, description="Требуется доработать REST API склада журнального теста и тесты.")
    answers = iter([first, again])
    sent = []

    async def fake_parse(context, candidate, about=""):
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


def test_a_run_of_messages_with_nothing_to_read_does_not_stall_a_chat():
    """The cursor used to move only on a new message with text. A hundred
    pictures or join notices in a row — one poll's worth — held it where it
    was, every poll read the same hundred, and the chat went unread for good."""
    tg_id = -1004567890123
    tg_store.add_source(tg_id, "Stall chat", "stallchat", "poll", 4242)
    source = next(s for s in tg_store.list_sources() if s["tg_id"] == tg_id)

    class Note:
        def __init__(self, i, text=""):
            self.id, self.raw_text, self.sender = i, text, None
            self.media = object() if i % 2 and not text else None
            self.date = datetime.now(UTC)

    history = [Note(i) for i in range(1, 151)] + [Note(151, "нужен бот, после ста картинок")]

    class Client:
        def iter_messages(self, peer, min_id, reverse, limit):
            async def gen():
                for msg in [m for m in history if m.id > min_id][:limit]:
                    yield msg
            return gen()

    got = []

    async def sink(item):
        got.append(item.external_id)
        return True

    saved = tg._client, tg._sink
    tg._client, tg._sink = Client(), sink
    try:
        for _ in range(3):
            source = next(s for s in tg_store.list_sources() if s["tg_id"] == tg_id)
            asyncio.run(tg._catch_up(source))
    finally:
        tg._client, tg._sink = saved
        tg_store.remove_source(tg_id)
    assert got == ["151"], f"the message after the run was never read: {got}"
    skipped = store.conn().execute(
        "SELECT COUNT(*) n, MAX(updated) - MIN(at) span FROM journal WHERE source = ?",
        (reader.source_key(tg_id),)).fetchone()
    assert skipped["n"] == 75, "each picture journalled, the join notices not"


def test_the_dump_tells_a_lost_post_from_one_the_bot_read():
    """scripts/dump_all.py is what says no order was lost, so the worst bug it
    can have is calling a post read that nobody judged: given up, a row left
    at `passed`, a Reddit post skipped as too old. And a mailbox that drops
    the connection keeps what was read; a renumbered one reads as missed."""
    import imaplib
    import importlib.util
    import types

    spec = importlib.util.spec_from_file_location(
        "dump_all", pathlib.Path(__file__).parent / "scripts" / "dump_all.py")
    dump = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(dump)
    from src.tgparser.sources.mail import adapter as mail

    now = int(time.time())
    known = dump.Known(
        orders={"u/o": (5, "b"), "u/board": (9, "a")}, tiers={5: "b", 9: "a", 7: "a"},
        seen={"s": {"seen"}}, queued={"s": {"q"}}, horizon=now - 86400,
        journal={("s", "j"): ("stage1", None, None), ("s", "sk"): ("skipped", "before_added", None),
                 ("s", "old"): ("skipped", "too_old", None), ("s", "gu"): ("gave_up", None, None),
                 ("s", "st"): ("passed", None, None), ("s", "q"): ("passed", None, None),
                 ("s", "o2"): ("dup", None, 7), ("s", "b2"): ("stage1", None, None)})

    def prod(ext, url="u/x", at=now, floor=0, unread=False):
        return dump._prod(known, "s", ext, url, at, floor, unread)["prod"]

    assert prod("x", "u/o") == "order" and prod("o2") == "order" and prod("q") == "queued"
    assert prod("old") == prod("gu") == prod("st") == "lost", "never judged is not rejected"
    assert prod("sk") == "skipped" and prod("j", at=0) == "rejected" and prod("seen") == "rejected"
    assert prod("b2", "u/board") == "rejected", "its own row beats a link other posts share"
    assert prod("new", at=now - 2 * 86400) is None and prod("new", floor=now + 1) is None
    assert prod("new", unread=True) == "unread" and prod("new") == "missed"

    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.execute("CREATE TABLE mail_state (key TEXT, value TEXT)")
    db.executemany("INSERT INTO mail_state VALUES (?,?)",
                   [("last_uid", "10"), ("uidvalidity", "1"), (mail.LI_SINCE, str(now))])
    db.execute("CREATE TABLE stats (day TEXT, source TEXT, kind TEXT, n INT)")
    db.execute("INSERT INTO stats VALUES ('2000-01-01', 'mail:n8n', 'letters', 1)")
    feed = types.SimpleNamespace(source="mail:n8n")

    def topic(ext):
        return Post(source="mail:n8n", external_id=ext, text="t", url=f"https://f/t/{ext}",
                    created_at=now - 60)

    letters = {5: ("ok", feed, [topic("41")]), 6: ("reply", feed, []), 7: ("foreign", None, []),
               11: ("ok", feed, [topic("42")]), 12: None}
    validity = [b"1"]

    class Box:
        def __init__(self, *a, **kw):
            pass

        def login(self, *a):
            pass

        def select(self, *a, **kw):
            return "OK", [b"5"]

        def response(self, name):
            return name, list(validity)

        def uid(self, cmd, *a):
            if cmd == "SEARCH":
                return "OK", [b" ".join(str(u).encode() for u in letters)]
            if letters[int(a[0])] is None:
                raise imaplib.IMAP4.abort("socket error: EOF")
            return "OK", [(b"x", a[0].encode())]

        def logout(self):
            pass

    def read():
        report, rows = dump._mail(dump.Known(horizon=now - 86400), db,
                                  types.SimpleNamespace(days=7))
        return report, {r.get("external_id") or r["verdict"]: r["prod"] for r in rows}

    saved = imaplib.IMAP4_SSL, mail.examine, mail.USER, mail.PASSWORD
    imaplib.IMAP4_SSL, mail.USER, mail.PASSWORD = Box, "u", "p"
    mail.examine = lambda raw: letters[int(raw)]
    try:
        report, got = read()
        assert got == {"41": "missed", "reply": "headers", "42": "unread"}, got
        assert "at uid 12" in report["error"], "a dropped connection keeps the letters before it"
        validity[0] = b"2"
        report, got = read()
        assert report["renumbered"] and got["42"] == "missed", "renumbered: never to be read"
    finally:
        imaplib.IMAP4_SSL, mail.examine, mail.USER, mail.PASSWORD = saved


def test_the_dump_reads_every_subreddit_back_a_week_under_the_floor():
    """Reddit serves a listing a thousand entries deep, and two hundred
    subreddits in one URL are hours of it: the check reads them in groups, and
    a group that hits the floor before the week is split until every one
    reaches it. A post of the week nobody read is missed, whichever it was."""
    import importlib.util
    import tempfile
    import types

    spec = importlib.util.spec_from_file_location(
        "dump_all", pathlib.Path(__file__).parent / "scripts" / "dump_all.py")
    dump = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(dump)
    from src.tgparser.sources.reddit import adapter as rd
    from src.tgparser.sources.reddit import rss

    now = int(time.time())
    # Two busy subreddits, a post every 12 minutes for 8 days, and ten quiet ones.
    names = ["a1", "a2"] + [f"q{i}" for i in range(10)]
    posts = {name: [now - k * (720 if name.startswith("a") else 86400 // 2)
                    for k in range(960 if name.startswith("a") else 16)] for name in names}
    asked = []

    class Listing:
        def __init__(self, subs, **kw):
            self.subreddits = tuple(subs)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            pass

        async def entries(self, after=""):
            asked.append(len(self.subreddits))
            rows = sorted(((at, f"t3_{name}{k}", name) for name in self.subreddits
                           for k, at in enumerate(posts[name])), reverse=True)[:1000]
            ids = [row[1] for row in rows]
            start = ids.index(after) + 1 if after else 0
            return [{"id": i, "title": "t", "body": "b", "subreddit": name,
                     "created_utc": datetime.fromtimestamp(at, UTC).isoformat(),
                     "author": "/u/x", "permalink": f"/r/{name}/comments/{i[3:]}/"}
                    for at, i, name in rows[start:start + 100]]

    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.execute("CREATE TABLE reddit_subs (name TEXT, added_at INT)")
    db.executemany("INSERT INTO reddit_subs VALUES (?, ?)", [(n, now - 30 * 86400) for n in names])
    db.execute("CREATE TABLE seen (source TEXT, external_id TEXT, at INT)")
    db.execute("CREATE TABLE reddit_read (id INT, at INT)")
    db.execute("INSERT INTO reddit_read VALUES (1, ?)", (now - 600,))
    # The bot read everything but one busy post four days ago.
    known = dump.Known(seen={f"reddit:{n}": {f"{n}{k}" for k in range(len(posts[n]))
                                             if (n, k) != ("a2", 480)} for n in names},
                       horizon=now - 6 * 86400, made=now)
    saved = rss.Reddit, rd.REQUEST_GAP, dump.GROUP_POSTS
    # Every subreddit packed into one group, as a bot with no claims would guess.
    rss.Reddit, rd.REQUEST_GAP, dump.GROUP_POSTS = Listing, 0, 10**6
    try:
        with tempfile.TemporaryDirectory() as tmp:
            args = types.SimpleNamespace(days=7, reddit_pages=15, reddit_sub=None)
            with contextlib.redirect_stdout(None):
                report = asyncio.run(dump._reddit(known, db, args, pathlib.Path(tmp)))
            rows = [json.loads(line) for line in open(f"{tmp}/reddit.jsonl")]
    finally:
        rss.Reddit, rd.REQUEST_GAP, dump.GROUP_POSTS = saved
    week = sum(at >= now - 7 * 86400 for times in posts.values() for at in times)
    assert len(rows) == week and report["incomplete"] == [], report
    missed = [r for r in rows if r["prod"] == "missed"]
    assert [r["external_id"] for r in missed] == ["a2480"], missed
    assert max(asked) == len(names) and min(asked) == 1, "split down to the busy ones alone"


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


for name, fn in sorted(globals().items()):
    if name.startswith("test_"):
        fn()
        print(f"ok  {name}")
print("\nall checks passed")
