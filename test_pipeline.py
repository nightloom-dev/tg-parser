"""Self-check: dedup, drafted replies, rendering, claim atomicity, thread fan-out.

    uv run python test_pipeline.py
"""

import os

os.environ.update(
    TG_API_ID="1", TG_API_HASH="x", TG_SESSION="",
    BOT_TOKEN="123456:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw",
    ADMIN_IDS="7", LLM_API_KEY="x", DB_PATH=":memory:",
)

import asyncio  # noqa: E402
import json  # noqa: E402
from difflib import SequenceMatcher  # noqa: E402

from src.tgparser import bot, db, llm, pipeline, reader  # noqa: E402
from src.tgparser.config import cfg  # noqa: E402

db.connect()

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
VACANCY = """В штат ищем python-разработчика, оклад 200к, офис, испыт. срок месяц."""


def _age(order_id: int, seconds: int) -> None:
    """Backdate one order. Scoped to a single row: the whole file shares a database."""
    db._db.execute(
        "UPDATE orders SET created_at = created_at - ? WHERE id=?", (seconds, order_id)
    )
    db._db.commit()


def test_dedup():
    a, b, c = (pipeline.normalize(x) for x in (ORDER, REPOST, OTHER))
    assert a and "backend" in a and "фигма" not in a
    oid = db.insert_order(a, ORDER, ["https://t.me/chat1/10"])
    assert pipeline.find_duplicate(b) == oid, "reworded repost must collapse into the original"
    assert pipeline.find_duplicate(c) is None, "an unrelated order must not collapse"


def test_fingerprint_ignores_cosmetics():
    """What a repost keeps is the words. Everything around them moves."""
    assert pipeline.fingerprint(REAL) == pipeline.fingerprint(REAL.upper())
    assert pipeline.fingerprint(REAL) == pipeline.fingerprint(
        "🔥🔥 Нужен телеграм-бот на python\n\nс оплатой через юкассу — бюджет 40к, срок 2 недели!!!"
    ), "emoji, case, line breaks and punctuation are not part of the message"
    assert pipeline.fingerprint(REAL) != pipeline.fingerprint(REAL + " UP, всё ещё актуально")
    assert pipeline.fingerprint("  ...  ") == "", "a message with no words has no fingerprint"


def test_dedup_window_outlives_the_old_half_hour():
    """The reported bug: delete the post, send it again 40 minutes later, and the
    old 30-minute window had already forgotten it."""
    assert cfg.dedup_window >= 3600, "half an hour is not long enough to catch a repost"
    norm, text_hash = pipeline.normalize(SHOP_ORDER), pipeline.fingerprint("сверстать 5 страниц")
    oid = db.insert_order(norm, SHOP_ORDER, ["https://t.me/c/9/1"], text_hash)
    _age(oid, 2400)

    assert pipeline.find_duplicate(norm, text_hash) == oid, "40 minutes on, still the same order"
    assert pipeline.find_duplicate(norm) == oid, "and the fuzzy path agrees"

    # Past the window it is fair game again — otherwise a monthly repost of a
    # standing offer could never be picked up a second time.
    _age(oid, cfg.dedup_window)
    assert pipeline.find_duplicate(norm, text_hash) is None


def test_overlap_prefilter_is_what_actually_separates_orders():
    """The prefilter is what makes a day-long window affordable, so it must never
    be the thing that loses a repost."""
    stored = pipeline.normalize(ORDER)
    # Same order, rewritten only in case endings — the worst case for matching
    # whole words, and the reason the prefilter compares word stems.
    inflected = pipeline.normalize({
        "role": "Backend-разработчика", "stack": ["Python", "FastAPI", "PostgreSQL"],
        "description": "Нужен допил REST API интернет-магазину и покрытие тестов.",
    })
    marks = pipeline.shingles(stored)
    assert pipeline.overlap(marks, pipeline.shingles(inflected)) >= cfg.dedup_overlap
    assert pipeline.find_duplicate(inflected) is not None, "inflection is not a new order"

    # And what it buys: SequenceMatcher's own cheap bound compares character
    # counts, which two unrelated Russian texts of similar length always share.
    unrelated = pipeline.normalize({
        "role": "DevOps-инженер", "stack": ["Kubernetes", "Terraform"],
        "description": "Перенести кластер в новый регион и настроить мониторинг на Grafana.",
    })
    assert SequenceMatcher(None, stored, unrelated).quick_ratio() > 0.7, \
        "the character bound cannot tell these apart — that is the whole point"
    assert pipeline.overlap(marks, pipeline.shingles(unrelated)) < cfg.dedup_overlap
    assert pipeline.find_duplicate(unrelated) is None


def test_same_client_gets_a_lower_bar():
    """A client reposting their own task rewrites more of it than a copy-paste
    between two chats does, so the same handle buys a lower similarity bar."""
    stored, candidate = pipeline.normalize(ORDER), pipeline.normalize(REWORD)
    ratio = SequenceMatcher(None, stored, candidate).ratio()
    assert cfg.dedup_ratio_client <= ratio < cfg.dedup_ratio, f"fixture drifted to {ratio:.2f}"

    oid = db.insert_order(
        stored, ORDER, ["https://t.me/c/8/1"], "", pipeline.client_key("@ShopOwner")
    )
    assert pipeline.find_duplicate(candidate, client="@shopowner") == oid, "same client, one order"
    assert pipeline.find_duplicate(candidate, client="@stranger") is None, \
        "a stranger posting something vaguely similar is a different order"
    assert pipeline.find_duplicate(candidate) is None, "and so is an order with no client at all"


def test_append_link():
    oid = db.insert_order("unique fingerprint alpha", ORDER, ["https://t.me/a/1"])
    assert db.append_link(oid, "https://t.me/b/2") == ["https://t.me/a/1", "https://t.me/b/2"]
    assert db.append_link(oid, "https://t.me/b/2") is None, "same link must not be added twice"


def test_claim_is_atomic():
    assert db.claim(-1001, 55) is True
    assert db.claim(-1001, 55) is False, "a message must never be processed twice"
    assert db.claim(-1001, 56) is True


def test_join_throttle():
    assert db.joins_today() == 0
    for i in range(3):
        db.add_source(-500 - i, f"joined {i}", None, "live")
    # Public sources are polled, never joined, so they must not consume the quota.
    for i in range(20):
        db.add_source(-900 - i, f"public {i}", f"pub{i}", "poll")
    assert db.joins_today() == 3


def test_ref_parsing():
    assert reader._parse_ref("https://t.me/+AbCdEf") == ("invite", "AbCdEf")
    assert reader._parse_ref("t.me/joinchat/XyZ") == ("invite", "XyZ")
    assert reader._parse_ref("http://telegram.me/py_jobs/") == ("ref", "py_jobs")
    assert reader._parse_ref("@py_jobs") == ("ref", "py_jobs")
    assert reader._parse_ref("-1001234567890") == ("ref", "-1001234567890")


def test_peer_survives_restart():
    """The crash this guards: a bare id needs an access_hash Telethon no longer has."""
    from telethon.tl import types

    db.add_source(-1004339003378, "Канал с хэшем", "hashed", "poll", access_hash=8899)
    db.add_source(-4339003379, "Обычная группа", None, "poll")
    db.add_source(-1004339003380, "Старая строка", "legacy", "poll")

    by_id = {s["tg_id"]: s for s in db.list_sources()}

    peer = reader._peer(by_id[-1004339003378])
    assert isinstance(peer, types.InputPeerChannel)
    assert (peer.channel_id, peer.access_hash) == (4339003378, 8899)

    # Basic groups have no access_hash at all, so a missing one is not a defect.
    assert reader._peer(by_id[-4339003379]) == types.InputPeerChat(4339003379)

    # Written before the column existed: fall back to the username, not the id.
    assert reader._peer(by_id[-1004339003380]) == "legacy"

    # Re-adding it backfills the hash, and the fallback gives way to a real peer.
    db.set_access_hash(-1004339003380, 4242)
    repaired = reader._peer({s["tg_id"]: s for s in db.list_sources()}[-1004339003380])
    assert (repaired.channel_id, repaired.access_hash) == (4339003380, 4242)


def test_drop_needs_no_network():
    """A dead chat can no longer be resolved — that is exactly when /remove matters."""
    db.add_source(-1007777777777, "Приватный клуб", None, "live")
    db.add_source(-1008888888888, "Работа для Python", "py_jobs", "poll")

    for ref in ("-1008888888888", "@py_jobs", "https://t.me/py_jobs", "PY_JOBS"):
        assert reader._find_local(ref)["tg_id"] == -1008888888888, ref
    assert reader._find_local("@nope") is None

    # reader.client is None here, so any network call would raise instead of pass.
    assert asyncio.run(reader.drop("-1007777777777")) == "Удалён «Приватный клуб»."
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

    # A stated reason outranks any quote — that is the digest and vacancy case.
    assert llm.tier({"reject": "digest", "dev_evidence": "веб-дизайнер"}, REAL) == "b"
    assert llm.tier({"reject": "nonsense", "dev_evidence": "телеграм-бот на python"}, REAL) == "a", \
        "an unknown reason is not a reason"


def test_junk_is_never_delivered():
    """Self-promo, ads and non-dev roles are counted but never sent anywhere."""
    sent = []
    orig_parse, orig_publish = llm.parse, pipeline._publish

    async def fake_parse(context, candidate):
        reason = candidate.removeprefix("причина:").strip() or None
        return dict(ORDER, tier="b", reject=reason, is_order=True)

    async def fake_publish(payload, item):
        sent.append(payload["reject"])

    llm.parse, pipeline._publish = fake_parse, fake_publish
    try:
        for reason in ("self_promo", "not_dev", "no_task", "vacancy", None):
            # A real text, because dedup now hashes it before anything else runs.
            item = {"tg_id": -1009, "text": f"причина:{reason or ''}", "context": [],
                    "link": "l", "sender": None}
            asyncio.run(pipeline._handle(item))
    finally:
        llm.parse, pipeline._publish = orig_parse, orig_publish

    assert sent == ["vacancy", None], f"only deliverable rejects pass through, got {sent}"


def test_exact_repost_never_reaches_the_expensive_model():
    """Delete the post, send it again an hour later: new id, new link, same words.

    Nothing upstream notices — `seen` is keyed by message id — so the check has
    to be the text itself, and it has to happen before stage 2 is billed again.
    """
    parsed, edited, delivered = [], [], []

    async def fake_parse(context, candidate):
        parsed.append(candidate)
        return dict(BOT_ORDER, tier="a", reject=None, is_order=True, client="@botclient")

    async def fake_draft(payload, text):
        return None

    async def fake_deliver(order_id, payload, links):
        delivered.append(order_id)

    async def fake_refresh(order_id, payload, links):
        edited.append(links)

    saved = llm.parse, llm.draft_reply, bot.deliver, bot.refresh
    llm.parse, llm.draft_reply = fake_parse, fake_draft
    bot.deliver, bot.refresh = fake_deliver, fake_refresh
    try:
        def item(msg_id):
            return {"tg_id": -1012, "text": REAL, "context": [],
                    "link": f"https://t.me/c/1/{msg_id}", "sender": "@botclient"}

        asyncio.run(pipeline._handle(item(1)))
        assert len(delivered) == 1, "the first sighting is an order"
        _age(delivered[0], 3600)
        asyncio.run(pipeline._handle(item(2)))
    finally:
        llm.parse, llm.draft_reply, bot.deliver, bot.refresh = saved

    assert len(parsed) == 1, "an hour-old exact repost must not be parsed again"
    assert len(delivered) == 1, "and must not open a second card"
    assert edited == [["https://t.me/c/1/1", "https://t.me/c/1/2"]], \
        "the card is rewritten instead — the original link is usually dead by now"
    today = db.day()
    assert db.stats_between(today, today)[-1012]["dupes"] == 1


def test_draft_reply_rides_along_with_the_order():
    """A new order gets a first message to the client, stored with the card."""
    sent = []

    async def fake_parse(context, candidate):
        return dict(SHOP_ORDER, tier="a", reject=None, is_order=True, client="@shop")

    async def fake_draft(payload, text):
        assert "Верстальщик" in json.dumps(payload, ensure_ascii=False), "fields reach the model"
        assert text == LANDING, "and so does the client's own wording"
        return "Привет! Увидел задачу на вёрстку пяти страниц по макету — это к нам."

    async def fake_deliver(order_id, payload, links):
        sent.append((order_id, payload))

    saved = llm.parse, llm.draft_reply, bot.deliver
    llm.parse, llm.draft_reply, bot.deliver = fake_parse, fake_draft, fake_deliver
    try:
        asyncio.run(pipeline._handle({
            "tg_id": -1013, "text": LANDING, "context": [],
            "link": "https://t.me/c/2/1", "sender": "@shop",
        }))
    finally:
        llm.parse, llm.draft_reply, bot.deliver = saved

    assert len(sent) == 1
    order_id, payload = sent[0]
    assert payload["reply"].startswith("Привет! Увидел задачу на вёрстку")
    stored = json.loads(db.get_order(order_id)["payload"])
    assert stored["reply"] == payload["reply"], "a restart must not lose the draft"
    today = db.day()
    assert db.stats_between(today, today)[-1013]["replies"] == 1

    # The card carries a button, not the draft: a bound topic is read by a whole
    # team and only one of them writes to the client.
    keyboard = bot._keyboard(order_id, payload)
    assert keyboard.inline_keyboard[0][0].callback_data == f"reply:{order_id}"
    assert bot._keyboard(order_id, dict(payload, reply=None)) is None, "no draft, no button"
    assert "Привет" not in bot.render(payload, ["https://t.me/c/2/1"])


def test_draft_is_only_drafted_for_the_configured_tiers():
    """Doubtful cards are the bulk of the feed. Drafting for them by default
    would double the bill for orders nobody is going to answer."""
    assert cfg.reply_tiers == frozenset({"a"}), "clean orders only, out of the box"
    drafted = []

    async def fake_parse(context, candidate):
        return dict(OTHER, tier="b", reject="vacancy", is_order=True, client="@hr")

    async def fake_draft(payload, text):
        drafted.append(text)
        return "не должно случиться"

    saved = llm.parse, llm.draft_reply, bot.deliver
    llm.parse, llm.draft_reply = fake_parse, fake_draft

    async def fake_deliver(order_id, payload, links):
        assert "reply" not in payload

    bot.deliver = fake_deliver
    try:
        asyncio.run(pipeline._handle({
            "tg_id": -1014, "text": VACANCY, "context": [],
            "link": "https://t.me/c/3/1", "sender": "@hr",
        }))
    finally:
        llm.parse, llm.draft_reply, bot.deliver = saved
    assert drafted == [], "tier b is outside REPLY_TIERS by default"


def test_draft_reply_is_shaped_by_the_order_not_by_a_template():
    """A landing page and a year of app development must not get the same
    reply, so the prompt carries no template: only who we are, the range a
    reply can take, and the order itself. What goes over the wire is the
    product here, so it is worth pinning down."""
    seen = {}
    body = {"size": "medium", "reply": "Привет! Увидел задачу на бота. " + "и так далее. " * 300}

    def responder():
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
        draft = asyncio.run(llm.draft_reply(ORDER, REAL))
        assert len(draft) == cfg.reply_max_chars, "a draft nobody will read is trimmed"
        assert seen["model"] == cfg.model_reply
        system = seen["system"]
        assert "Пишу по задаче на" not in system, "no template: the shape is the model's call"
        assert "Web3/Web2" in system, "who we are is the one fixed part, and it reaches the model"
        assert llm.REPLY_ABOUT_US in system
        for anchor in ("small", "medium", "large"):
            assert anchor in system, f"the range of replies is spelled out ({anchor})"
        assert "Never ask what" in system, "no asking what the post already answers"
        assert str(cfg.reply_max_chars) in system
        assert '"size"' in system, "the model commits to a size before it writes"
        assert REAL in seen["user"], "the client's own wording, where the gaps are"
        assert "FastAPI" in seen["user"], "and the parsed fields"

        # A long brief is the order whose reply has to be sized up, so the model
        # must see the same window stage 2 reads — not a 2000-character cut.
        brief = "Нужно мобильное приложение доставки. " + "Подробности требований. " * 130
        assert len(brief) > 3000
        asyncio.run(llm.draft_reply(ORDER, brief))
        assert brief in seen["user"], "a long brief reaches the model whole"

        del body["size"]
        assert asyncio.run(llm.draft_reply(ORDER, REAL)), "size is a hint for the log, not a gate"
        body["size"] = "huge"
        assert asyncio.run(llm.draft_reply(ORDER, REAL)), "and an unknown size is not fatal"

        body["reply"] = "   "
        assert asyncio.run(llm.draft_reply(ORDER, REAL)) is None, "an empty draft is no draft"
    finally:
        llm.client = orig
        llm._fails, llm._alerted_at = 0, None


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
    llm.client, cfg.reply_timeout = lambda: Stuck, 0.05
    try:
        assert asyncio.run(llm.draft_reply(ORDER, REAL)) is None
    finally:
        llm.client, cfg.reply_timeout = orig_client, orig_timeout
        llm._fails, llm._alerted_at = 0, None


def test_draft_button_delivers_to_whoever_taps_it():
    """A whole team reads a bound topic, so the draft is pulled, not pushed.

    Routed through the real dispatcher: the filter, the callback data and the
    three answers are the part that only breaks in production otherwise.
    """
    from datetime import datetime

    from aiogram import Bot
    from aiogram.exceptions import TelegramForbiddenError
    from aiogram.types import CallbackQuery, Chat, Message, Update, User

    order_id = db.insert_order("draft fixture", {"role": "Верстальщик", "reply": "Привет!"}, ["l"])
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


def test_draft_is_rendered_as_a_copy_block():
    text = bot.render_draft({"role": "Верстальщик", "reply": "Привет!\n1. <b>Макет</b>?"})
    assert "<pre>" in text and "Верстальщик" in text
    assert "&lt;b&gt;Макет&lt;/b&gt;" in text, "a draft is text, never markup"


def test_llm_alerts_after_repeated_failures():
    """A dead provider must reach the admins, once, and again only after the
    cooldown — not on every request for six hours."""
    sent = []
    orig_alert, orig_client = bot.alert, llm.client
    llm._fails, llm._alerted_at = 0, None

    async def fake_alert(text):
        sent.append(text)

    class Boom:
        class chat:
            class completions:
                @staticmethod
                async def create(**kw):
                    raise RuntimeError("401 subscription expired")

    bot.alert, llm.client = fake_alert, lambda: Boom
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
            llm._alerted_at -= llm.cfg.llm_alert_every
            try:
                await llm._json_call("m", "s", "u")
            except RuntimeError:
                pass
            assert len(sent) == 2, "a lasting outage is re-reported after the cooldown"

        asyncio.run(run())
        assert llm._fails == 7

        # And recovery closes the loop.
        class Fine:
            class chat:
                class completions:
                    @staticmethod
                    async def create(**kw):
                        return type("R", (), {"choices": [type("C", (), {
                            "message": type("M", (), {"content": '{"ids": []}'})})]})
        llm.client = lambda: Fine
        assert asyncio.run(llm._json_call("m", "s", "u")) == {"ids": []}
        assert llm._fails == 0 and llm._alerted_at is None
        assert len(sent) == 3 and "снова" in sent[2]
    finally:
        bot.alert, llm.client = orig_alert, orig_client
        llm._fails, llm._alerted_at = 0, None


def test_a_stray_model_costs_a_retry_not_the_batch():
    """`openrouter/free` is a different model every call, and some of them are
    not chat models at all — a content-safety classifier answers "User Safety:
    safe" to any prompt. That used to send the whole batch past stage 1."""
    replies = ["User Safety: safe", "```json\n{\"ids\": [1]}\n```"]
    calls = []
    orig_alert, orig_client = bot.alert, llm.client
    llm._fails, llm._alerted_at = 0, None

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
        llm.client = lambda: answering(replies)
        assert asyncio.run(llm.classify(["чат", "ищу разработчика"])) == [False, True]
        assert len(calls) == 2, "the unusable answer is retried, not swallowed"
        assert llm._fails == 0, "a retry that worked is not an outage"

        # Fenced or prefixed, the object still gets dug out without a second call.
        llm.client = lambda: answering(['Here you go:\n{"ids": [0]}'])
        assert asyncio.run(llm.classify(["ищу бота"])) == [True]

        # And when nothing parses, the old promise holds: recall over precision.
        llm.client = lambda: answering(["nope"] * llm._JSON_ATTEMPTS)
        assert asyncio.run(llm.classify(["a", "b"])) == [True, True]
    finally:
        bot.alert, llm.client = orig_alert, orig_client
        llm._fails, llm._alerted_at = 0, None


def test_tier_b_stays_out_of_group_feeds():
    db.add_target(-1005555555555, 7, "Команда / Заказы")
    db.add_subscriber(4242)
    assert (-1005555555555, 7) in bot._destinations("a")
    assert (-1005555555555, 7) not in bot._destinations("b"), "doubtful cards never hit a feed"
    assert (4242, 0) in bot._destinations("b"), "but they do reach a private chat"
    db.remove_target(-1005555555555, 7)


def test_render():
    one = bot.render(ORDER, ["https://t.me/chat1/10"])
    assert "1500$" in one and "FastAPI" in one and "Источник" in one
    assert "Найдено в" not in one

    many = bot.render(ORDER, ["https://t.me/a/1", "https://t.me/b/2"])
    assert "Найдено в 2 чатах" in many

    assert len(bot.render(dict(ORDER, description="д" * 9000), [])) <= 4096

    escaped = bot.render(dict(ORDER, role="<b>inject</b>"), [])
    assert "&lt;b&gt;inject" in escaped, "user text must be HTML-escaped"

    doubtful = bot.render(dict(ORDER, tier="b", reject="vacancy"), [])
    assert "Спорное" in doubtful and "вакансия" in doubtful, "tier B must say why"
    assert "Спорное" not in one, "a clean order carries no banner"


def test_destinations_cover_threads_and_dms():
    db.add_target(-1001234567890, 42, "Команда / Заказы")
    db.add_target(-1009876543210, 0, "Группа без тем")
    db.add_subscriber(777)
    dests = bot._destinations()
    assert (-1001234567890, 42) in dests, "topic must be addressed by thread id"
    assert (-1009876543210, 0) in dests, "plain group posts with no thread id"
    assert (777, 0) in dests, "DM subscribers still get a copy"

    db.remove_target(-1001234567890, 42)
    assert (-1001234567890, 42) not in bot._destinations()


def test_stats_accumulate_per_chat():
    db.bump(-1001, "cheap", 20)
    db.bump(-1001, "cheap")
    db.bump(-1001, "smart", 3)
    db.bump(-1002, "cheap", 5)
    db.bump(0, "recap")  # process bookkeeping, must never show up as a chat

    today = db.day()
    data = db.stats_between(today, today)
    assert data[-1001] == {"cheap": 21, "smart": 3}, "counters must add, not overwrite"
    assert data[-1002]["cheap"] == 5
    assert 0 not in data, "tg_id 0 is bookkeeping, not chat traffic"

    db.bump_many("passed", {-1001: 2, -1002: 1})
    assert db.stats_between(today, today)[-1001]["passed"] == 2

    # Yesterday has no rows, so a range that excludes today must come back empty.
    assert db.stats_between(db.day(-1), db.day(-1)) == {}


def test_recap_is_claimed_once():
    assert db.claim_recap("2026-01-01") is True
    assert db.claim_recap("2026-01-01") is False, "a restart must not resend the recap"
    assert db.claim_recap("2026-01-02") is True


def test_render_stats():
    data = {-1001: {"seen": 40, "cheap": 40, "passed": 6, "smart": 6, "orders": 2,
                    "maybe": 3, "dupes": 1, "dropped": 2, "rej:not_dev": 2, "rej:digest": 1},
            -1002: {"seen": 9, "cheap": 9, "passed": 0, "smart": 0, "rej:not_dev": 4}}
    blocks = bot.render_stats("Итоги", data, {-1001: "Фриланс <чат>"}, [ORDER, OTHER])
    text = bot._plain(blocks)

    assert "Фриланс <чат>" in text, "blocks carry plain strings, no markup to escape"
    assert "-1002" in text, "an unknown source falls back to its id"
    assert text.index("Фриланс") < text.index("-1002"), "chats with orders rank first"
    assert "figma 1" in text.lower(), "top stack comes from the period's orders"
    assert "спорных 3" in text and "мимо 2" in text, "the new counters show up in the summary"
    assert "не разработка 6" in text, "reject reasons are summed across sources"

    # The wire format is what Telegram validates, so build it here too.
    from aiogram.types import InputRichMessage
    assert InputRichMessage(blocks=blocks).model_dump(exclude_none=True)["blocks"][0]["size"] == 2

    empty = bot.render_stats("x", {}, {}, [])
    assert len(bot._plain(empty)) < 200, "empty period stays short"


for name, fn in sorted(globals().items()):
    if name.startswith("test_"):
        fn()
        print(f"ok  {name}")
print("\nall checks passed")
