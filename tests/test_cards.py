"""Cards: what one says, its buttons, drafted replies, pitches and where it goes.

Run through test_pipeline.py at the repo root.
"""

import asyncio
import json
import os
import re
from datetime import datetime

from src.tgparser.core import config, dedup, llm, notify, pipeline, store
from src.tgparser.core.config import cfg
from src.tgparser.delivery import telegram as bot
from src.tgparser.sources.telegram import adapter as reader
from tests.helpers import (
    BOT_ORDER,
    ORDER,
    OTHER,
    REAL,
    SHOP_ORDER,
    other_database,
    post,
    profile_dir,
)

LANDING = """Нужно сверстать 5 страниц по макету из фигмы, адаптив обязателен."""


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


def test_draft_is_rendered_as_a_copy_block():
    text = bot.render_draft({"role": "Верстальщик", "reply": "Привет!\n1. <b>Макет</b>?"})
    assert "<pre>" in text and "Верстальщик" in text
    assert "&lt;b&gt;Макет&lt;/b&gt;" in text, "a draft is text, never markup"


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
