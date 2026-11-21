"""Cards: what one says, its buttons, pitches and where it goes.

Run through test_pipeline.py at the repo root.
"""

import asyncio
import json
import os
import re
from datetime import datetime
from zoneinfo import ZoneInfo

from src.tgparser.core import config, dedup, llm, notify, pipeline, store
from src.tgparser.core.config import cfg
from src.tgparser.delivery import telegram as bot
from src.tgparser.delivery import texts
from tests.helpers import (
    BOT_ORDER,
    MATCHED,
    NICHED,
    ORDER,
    OTHER,
    SHOP_ORDER,
    Msg,
    args,
    balanced,
    card_readers,
    flush,
    journalled,
    patched,
    post,
)


def test_a_button_an_older_version_drew_is_answered_not_left_spinning():
    """Cards still in the chats carry buttons an older version drew, and no
    handler takes them now: a tap gets an answer instead of a spinner.

    Routed through the real dispatcher: the filter and the order the handlers
    are tried in are the part that only breaks in production otherwise.
    """
    from datetime import datetime

    from aiogram import Bot
    from aiogram.types import CallbackQuery, Chat, Message, Update, User

    order_id = store.insert_order("stale button fixture", {"role": "Верстальщик"}, ["l"])
    answers = []

    class FakeBot(Bot):
        async def __call__(self, method, request_timeout=None):
            answers.append(getattr(method, "text", None))  # answerCallbackQuery
            return True

    fake = FakeBot(token=os.environ["BOT_TOKEN"])

    def tap(data: str) -> Update:
        user = User(id=7, is_bot=False, first_name="Ops")
        chat = Chat(id=-1005555555555, type="supergroup")
        return Update(update_id=1, callback_query=CallbackQuery(
            id="1", from_user=user, chat_instance="ci", data=data,
            message=Message(message_id=9, date=datetime.now(), chat=chat, from_user=user),
        ))

    async def taps():
        for data in (f"reply:{order_id}", "whatever"):
            await bot.dp.feed_update(fake, tap(data))
        await fake.session.close()

    real, bot.bot = bot.bot, fake
    try:
        asyncio.run(taps())
    finally:
        bot.bot = real

    assert answers == [texts.STALE] * 2 and "больше не работает" in texts.STALE, answers


def test_a_pitch_is_counted_per_mark_under_the_order_s_feed_and_day():
    """«Отписал» is each user's own mark, and what /stats reads to say where
    the orders users went for came from: one per mark, on the day the order
    arrived, and taken back whole. The user's own numbers (/me) count it on
    the day of the tap, under what `match.counted` names."""
    feed, today = "telegram:-1009090", store.day()
    order_id = store.insert_order("pitch fixture", dict(ORDER, source=feed), ["l"])
    kinds = ["pitched", "pitched:order", "pitched:niche:dev"]

    def count(on: str = today) -> int:
        return store.stats_between(on, on).get(feed, {}).get("pitched", 0)

    def mine(user_id: int) -> dict[str, int]:
        return store.user_numbers(user_id, today, today)

    try:
        assert store.mark(order_id, 9105, True, kinds) is True and count() == 1
        assert store.marked(order_id, 9105) and not store.marked(order_id, 9106), \
            "a mark is the user's own"
        assert mine(9105) == dict.fromkeys(kinds, 1)
        assert store.mark(order_id, 9105, True, kinds) is False and count() == 1, \
            "a second tap of the same user is no second mark"
        assert store.mark(order_id, 9106, True, kinds) is True and count() == 2, \
            "another user's mark counts too: per mark, not per order"
        # What the day would be worked out as now no longer matters: a mark is
        # taken back off the rows it went into.
        store.conn().execute("UPDATE orders SET created_at = ? WHERE id = ?",
                             (store.now() - 5 * 86400, order_id))
        store.conn().commit()
        assert store.mark(order_id, 9105, False) is True and count() == 1
        assert not store.marked(order_id, 9105) and mine(9105) == {}, "nothing left of it"
        assert feed not in store.stats_between(store.day(-5), store.day(-5)), "no -1 anywhere else"
        assert store.mark(order_id, 9105, False) is False and count() == 1, \
            "nothing to take back twice"
        assert store.mark(10**9, 9105, True) is None, "a pruned order is said to be gone"

        # Filed on the order's day, not the tap's: an order from the 1st written
        # to on the 2nd is still one of the 1st's — and taking it back finds it there.
        old = store.insert_order("pitch fixture old", dict(OTHER, source=feed), ["l"])
        store.conn().execute("UPDATE orders SET created_at = ? WHERE id = ?",
                             (store.now() - 3 * 86400, old))
        store.conn().commit()
        assert store.mark(old, 9105, True, kinds) is True
        assert count(store.day(-3)) == 1 and count() == 1, "counted where the order is"
        assert mine(9105)["pitched"] == 1, "and in the user's numbers on the day of the tap"
        assert store.mark(old, 9105, False) is True and count(store.day(-3)) == 0

        nowhere = store.insert_order("pitch fixture no feed", dict(BOT_ORDER), ["l"])
        assert store.mark(nowhere, 9105, True) is True and store.marked(nowhere, 9105), \
            "an order from before the payload named its feed still takes the mark"
        assert store.mark(nowhere, 9105, False) is True, "and gives it back"
    finally:
        store.conn().execute("DELETE FROM stats WHERE source = ?", (feed,))
        store.conn().execute("DELETE FROM marks WHERE user_id IN (9105, 9106)")
        store.conn().execute("DELETE FROM user_days WHERE user_id IN (9105, 9106)")
        store.conn().commit()


def test_pitch_button_is_each_user_s_own():
    """Routed through the real dispatcher, like the stale button: the filter,
    the callback data, the answer — and only the tapped copy redrawn. One
    user's «Отписал» changes nobody else's card, and nobody is shown who
    else wrote."""
    from datetime import datetime

    from aiogram import Bot
    from aiogram.types import CallbackQuery, Chat, Message, Update, User

    feed, today = "reddit:pitchtest", store.day()
    order_id = store.insert_order(
        "pitch button fixture", dict(SHOP_ORDER, **MATCHED, source=feed), ["https://t.me/c/2/9"]
    )
    alice, bob = 9201, 9202
    store.record_delivery(order_id, alice, 0, 77)
    store.record_delivery(order_id, bob, 0, 78)
    edits, answers = [], []

    class FakeBot(Bot):
        async def edit_message_text(self, text, chat_id=None, message_id=None, **kw):
            edits.append((chat_id, message_id, text, next(
                b for row in kw["reply_markup"].inline_keyboard for b in row if b.callback_data)))

        async def __call__(self, method, request_timeout=None):
            answers.append((method.text, bool(method.show_alert)))  # answerCallbackQuery
            return True

    fake = FakeBot(token=os.environ["BOT_TOKEN"])

    def tap(user_id: int, data: str, message_id: int) -> Update:
        user = User(id=user_id, is_bot=False, first_name=f"Ops{user_id}")
        return Update(update_id=1, callback_query=CallbackQuery(
            id="1", from_user=user, chat_instance="ci", data=data,
            message=Message(message_id=message_id, date=datetime.now(),
                            chat=Chat(id=user_id, type="private"), from_user=user),
        ))

    def count() -> int:
        return store.stats_between(today, today).get(feed, {}).get("pitched", 0)

    async def feed_one(update: Update) -> set[tuple[int, int]]:
        """The copies the tap redrew."""
        edits.clear()
        await bot.dp.feed_update(fake, update)
        return {(c, m) for c, m, *_ in edits}

    mark, take_back = f"pitch:{order_id}:1", f"pitch:{order_id}:0"

    async def taps():
        assert await feed_one(tap(alice, mark, 77)) == {(alice, 77)}, \
            "the tapped copy alone: nobody else's card changes"
        text, alert = answers[-1]
        assert text.startswith("Отмечено") and "ещё раз" in text and not alert, \
            "a toast, and how to take it back"
        assert count() == 1 and store.marked(order_id, alice) and not store.marked(order_id, bob)
        (_, _, card, button), = edits
        assert (button.text, button.callback_data) == ("✅ Отписал", take_back)
        assert "Ops" not in card and "Отписано" not in card, "no names on a card"

        # Her copy as it was before the mark, its redraw not arrived yet,
        # still offers to mark.
        assert await feed_one(tap(alice, mark, 77)) == {(alice, 77)}, \
            "an out-of-date copy is brought up to date, alone"
        assert "Уже отмечено" in answers[-1][0] and count() == 1, \
            "and a tap on it is no tap taking the mark back"
        assert await feed_one(tap(alice, take_back, 99)) == set(), \
            "a message that is not her copy of the card is not drawn as it"
        assert answers[-1] == (texts.STALE, True) and store.marked(order_id, alice)

        assert await feed_one(tap(bob, mark, 78)) == {(bob, 78)}
        assert answers[-1][0].startswith("Отмечено") and not answers[-1][1], \
            "a second user's mark is theirs, not a teammate's already taken"
        assert count() == 2, "counted per mark"
        assert await feed_one(tap(bob, take_back, 78)) == {(bob, 78)}
        assert answers[-1] == (texts.PITCH_OFF, False) and count() == 1
        assert edits[0][3].callback_data == mark and store.marked(order_id, alice), \
            "Bob's taking his back leaves Alice's where it was"
        assert await feed_one(tap(bob, take_back, 78)) == {(bob, 78)}
        assert "Отметки уже нет" in answers[-1][0] and count() == 1, "a double tap undoes nothing"
        assert store.user_numbers(alice, today, today).get("pitched") == 1
        assert store.user_numbers(bob, today, today).get("pitched") is None

        for data in ("pitch:424242424:1", "pitch:²:1", f"pitch:{order_id}"):
            await feed_one(tap(alice, data, 77))
            assert answers[-1] == (texts.order_gone(bot.ORDER_DAYS), True), data
        assert texts.order_gone(7) == "Эта карточка старше 7 дней - изменить отметку уже нельзя."
        assert "старше 1 дня" in texts.order_gone(1) and "старше 21 дня" in texts.order_gone(21)
        assert "баз" not in texts.order_gone(7), "nothing of the database the reader never sees"
        await fake.session.close()

    real, bot.bot = bot.bot, fake
    try:
        asyncio.run(taps())
    finally:
        bot.bot = real
        store.conn().execute("DELETE FROM stats WHERE source = ?", (feed,))
        store.conn().execute("DELETE FROM marks WHERE order_id = ?", (order_id,))
        store.conn().execute("DELETE FROM user_days WHERE user_id IN (?, ?)", (alice, bob))
        store.conn().commit()


def test_a_pitch_on_a_message_that_is_not_that_order_s_card_shows_nothing():
    """«Отписал» names its order in the button, and order ids are counted up
    one by one. A client that sends a button's data of its own on any message
    of the bot must not have that message redrawn as an order it was never
    sent: that would be every order, at once, on the free plan. The tap is
    taken only on the card the order was delivered as, and on an admin's own
    DM, where /last draws cards no delivery row has."""
    from tests.helpers import Phone, forget_users

    order_id = store.insert_order(
        "pitch forged fixture",
        dict(SHOP_ORDER, **MATCHED, title="Заказ, который до тебя не дошёл"),
        ["https://t.me/c/2/7"])
    eve, admin = Phone(9301, name="Eve"), Phone(7)
    try:
        eve.send("/start")
        welcome = eve.last
        assert eve.press(f"pitch:{order_id}:1", welcome) == texts.STALE and eve.alerts[-1]
        assert not eve.edits and "не дошёл" not in eve.text(welcome), \
            "the screen tapped is not drawn as the order"
        assert not store.marked(order_id, 9301), "and nothing is counted"

        # Delivered to her as another message: only that one is the card.
        store.record_delivery(order_id, 9301, 0, welcome + 50)
        assert eve.press(f"pitch:{order_id}:1", welcome) == texts.STALE and not eve.edits
        assert eve.press(f"pitch:{order_id}:1", welcome + 50) == texts.PITCH_ON
        assert eve.edits == [welcome + 50] and store.marked(order_id, 9301)

        # /last draws an admin the card in their DM with no delivery row.
        admin.send("/help")
        assert admin.press(f"pitch:{order_id}:1", admin.last) == texts.PITCH_ON
        assert admin.edits == [admin.last]
    finally:
        store.conn().execute("DELETE FROM marks WHERE order_id = ?", (order_id,))
        store.conn().execute("DELETE FROM deliveries WHERE order_id = ?", (order_id,))
        store.conn().execute("DELETE FROM user_days WHERE user_id IN (9301, 7)")
        store.conn().commit()
        forget_users(9301)


def test_card_buttons():
    # A payload an older version stored with its drafted reply draws no
    # button for it: there is nothing behind one now.
    buttons = bot._keyboard(42, dict(ORDER, reply="Привет!"), ["https://t.me/chat1/10"])
    ((post, pitch),) = buttons.inline_keyboard
    assert (post.text, post.url) == ("🔗 Открыть пост", "https://t.me/chat1/10"), \
        "the post, and no link to its text: the bot no longer sends one"
    assert (pitch.text, pitch.callback_data) == ("📨 Отписал", "pitch:42:1"), \
        "«Отписал» beside what a card is opened for, one row for both"
    assert max(len(texts.POST_BUTTON), len(texts.PITCH_BUTTON), len(texts.PITCHED_BUTTON)) \
        <= bot.HALF_ROW, "each fits half a phone's row"
    author = {"key": "telegram:4242", "name": "@spam"}
    admins = bot._keyboard(42, dict(ORDER, author=author), ["https://t.me/chat1/10"], admin=True)
    assert [[b.text for b in row] for row in admins.inline_keyboard] == \
        [["🔗 Открыть пост"], ["📨 Отписал", "🚫 Блок"]], \
        "with «Блок» too, the marks get a row of their own: three would be cut short"
    with patched(texts, "POST_BUTTON", "🔗 Открыть пост там, где нашли"):
        long = bot._keyboard(42, ORDER, ["https://t.me/chat1/10"]).inline_keyboard
    assert [len(row) for row in long] == [1, 1], "and so do two that would not fit"
    assert [[b.text for b in row] for row in bot._keyboard(42, ORDER, ["l"]).inline_keyboard] \
        == [["📨 Отписал"]], "a link Telegram would refuse is left out"
    marked = bot._keyboard(42, ORDER, [], marked=True).inline_keyboard
    assert (marked[-1][0].text, marked[-1][0].callback_data) == ("✅ Отписал", "pitch:42:0"), \
        "a marked card says so on the button, which offers to take it back"
    assert bot._keyboard(0, ORDER, []) is None, "and nothing to mark without an order"


def test_vacancies_reach_the_users():
    """A vacancy is a section of its own, «💼 Вакансия», and goes to the users
    whose settings take it, as an order does: there are no group feeds."""
    assert "vacancy" not in llm.REJECT_REASONS, "a section, never a reason to drop"
    assert "vacancies on staff" in llm.CLASSIFY_PROMPT, "so stage 1 lets them through"
    with card_readers(4243):
        assert 4243 in bot._destinations(dict(MATCHED, tier="v", section="vacancy"))
        assert bot._destinations(dict(MATCHED, tier="v", section="vacancy")) == \
            bot._destinations(dict(MATCHED, tier="a")), "the same people as an order"

        card = bot.render(dict(ORDER, title="Python-разработчик в офис", tier="v",
                               section="vacancy"), [])
        assert card.startswith("<b>Python-разработчик в офис</b>\n💼 Вакансия"), card
        assert "Спорное" not in card

        source = "telegram:-1006"
        sent = []

        async def fake_parse(context, candidate, about="", title_only=False):
            data = dict(ORDER, **NICHED, title="Go-разработчик в штат", section="vacancy",
                        is_order=True,
                        description="Ищем Go-разработчика в штат, офис в Берлине, оклад.")
            return dict(data, tier=llm.tier(data, candidate))

        async def deliver(order_id, payload, links):
            sent.append(payload)

        saved = llm.parse, notify.deliver
        llm.parse, notify.deliver = fake_parse, deliver
        try:
            asyncio.run(pipeline._handle(post(
                source, "v1", "Hiring a Go developer, full-time, on-site in Berlin.", "l")))
        finally:
            llm.parse, notify.deliver = saved
        assert [p["tier"] for p in sent] == ["v"]
        today = store.day()
        counted = store.stats_between(today, today)[source]
        assert counted.get("vacancies") == 1 and "maybe" not in counted, counted
        assert "rej:vacancy" not in counted, "delivered, so not among what the gate caught"

        # The same words read as an order by stage 2 the next time round: a card
        # of its own, never a link on the vacancy's card, which somebody who
        # reads orders and not vacancies will not be sent once cards are
        # matched to each user's settings. A vacancy repost still folds.
        text = "Hiring a Go developer, full-time, on-site in Berlin."
        same = dict(ORDER, **NICHED, title="Go-разработчик в штат", is_order=True,
                    description="Ищем Go-разработчика в штат, офис в Берлине, оклад.")
        saved = notify.deliver
        notify.deliver = deliver
        try:
            for tier, n in (("a", "v2"), ("v", "v3")):
                asyncio.run(pipeline._publish(
                    dict(same, tier=tier, section="vacancy" if tier == "v" else "order"),
                    post(source, n, text, f"l{n}"), dedup.fingerprint(text)))
        finally:
            notify.deliver = saved
        assert [p["tier"] for p in sent] == ["v", "a"], "the order got a card of its own"
        folded = store.get_order(journalled(source, "v3")["dup"]["order"])
        assert json.loads(folded["payload"])["tier"] == "v" and "lv3" in folded["links"], \
            "and the vacancy repost went onto the vacancy's order"

        # Verbatim, from another chat, before stage 2 is asked: the repost check
        # folds only into an order, so stage 2 reads it again.
        words = "Ищем Rust-разработчика: штат, офис в Казани, оклад, ДМС."
        reads = iter(["vacancy", "order"])

        async def parse_by_turn(context, candidate, about="", title_only=False):
            section = next(reads)
            data = dict(ORDER, **NICHED, title="Rust-разработчик", section=section, is_order=True,
                        reject=None, description="Rust-разработчик в Казань, оклад и ДМС.",
                        evidence="Rust-разработчика", stack=["Rust"], client="@kazan_hr")
            return dict(data, tier=llm.tier(data, candidate))

        saved = llm.parse, notify.deliver
        llm.parse, notify.deliver = parse_by_turn, deliver
        try:
            asyncio.run(pipeline._handle(post(source, "r1", words, "lr1")))
            asyncio.run(pipeline._handle(post("telegram:-1007", "r2", words, "lr2")))
        finally:
            llm.parse, notify.deliver = saved
        assert [p["tier"] for p in sent[2:]] == ["v", "a"], \
            "a verbatim copy read as an order is not folded into the vacancy before stage 2"

        # Through the bot itself: the card reaches every user it matches.
        told = []

        async def catch(text):
            told.append(text)
            return True

        vacancy = dict(ORDER, **MATCHED, title="Go-разработчик в штат")
        vacancy.update(tier="v", section="vacancy")
        stored = store.insert_order("vacancy through the bot", vacancy, ["l"])
        saved = bot.alert, cfg.dry_run, bot._unsent_told, store.active_users
        bot.alert, cfg.dry_run, bot._unsent_told = catch, False, None
        try:
            asyncio.run(bot.deliver(stored, vacancy, ["l"]))
            sent_to = [m for m in flush() if "Go-разработчик в штат" in m[1]]
            assert sorted(c for c, _, _ in sent_to) == sorted(bot._destinations(vacancy))
            assert 4243 in [c for c, _, _ in sent_to], "a user gets the vacancy in DM"
            assert sent_to[0][1].startswith("<b>Go-разработчик в штат</b>\n💼 Вакансия")
            assert told == [], "it went somewhere: nothing to tell"
            store.active_users = list
            for n in (1, 2):
                asyncio.run(bot.deliver(store.insert_order(f"vacancy to nobody {n}", vacancy, ["l"]),
                                        vacancy, ["l"]))
        finally:
            bot.alert, cfg.dry_run, bot._unsent_told, store.active_users = saved
        assert len(told) == 1 and "/start" in told[0] and "/bind" not in told[0], \
            "a card that reaches nobody is said to the admins, once a day"


def test_a_vacancy_in_russia_or_belarus_is_no_longer_marked():
    """The country a vacancy hires in is a fact like any other, for each user's
    own filter: no card is headed «РФ» or «в рублях» any more, and an older
    order whose payload still says so is drawn without it."""
    answer = {}

    async def fake_json_call(model, system, user, check=None):
        return dict(answer)

    answer.update({"is_order": True, "section": "vacancy", "title": "Python-разработчик",
                   "country": "RU", "budget": "200 000 ₽", "market": "РФ"})
    saved = llm._json_call
    llm._json_call = fake_json_call
    try:
        data = asyncio.run(llm.parse((), "Ищем Python-разработчика в штат"))
    finally:
        llm._json_call = saved
    assert data["tier"] == "v", data
    head = bot.render(data, []).split("\n")[:2]
    assert head == ["<b>Python-разработчик</b>",
                    "💼 Вакансия · 💵 200 000 ₽ (≈ $2 200/мес)"], head
    old = dict(ORDER, title="Python-разработчик", tier="v", reject="vacancy", market="РФ")
    assert "РФ" not in bot.render(old, []), "an older order's marker is not drawn"
    assert not hasattr(llm, "PRIVATE_MARKETS")

# The cards the UX bar is held to: an order, one with no budget, a vacancy, a
# vacancy that is only a title, and one with a very long post. Each is read on
# a phone in two seconds: the title first, then what kind and how much — the
# two lines a notification shows — then which niche; the retelling under it;
# who and where at the foot; the post's own words folded last.
AT = int(datetime(2026, 9, 29, 20, 28, tzinfo=config.tz()).timestamp())
CARD = dict(ORDER, tier="a", section="order", title="Допилить REST API магазина",
            niches={"dev": ["backend"]}, budget="1500$", budget_usd=1500,
            source="reddit:forhire", posted_at=AT,
            description="Нужно допилить REST API интернет-магазина. Покрыть тестами. "
                        "Сдать до пятницы. Потом поддержка.")


def _drawn(payload: dict, links: list[str] | None = None, text: str | None = None,
           **kw) -> str:
    with patched(bot, "source_titles", lambda: {"reddit:forhire": "r/forhire"}):
        card = bot.render(payload, links or [], text, **kw)
    assert bot._units(card) <= 4096 and balanced(card), card
    return card


def test_a_long_dash_of_stage_2_is_drawn_as_a_plain_one():
    """The bot writes no long dash, so neither does what stage 2 wrote for
    its card; the post's own words are quoted as they were posted."""
    card = _drawn({"tier": "a", "section": "order", "niches": {"dev": []},
                   "title": "Бот \u2014 срочно", "budget": "500\u20131000$",
                   "description": "Нужен бот \u2014 за 2\u20133 дня.",
                   "red_flags": ["нет ТЗ \u2014 риск"]}, text="Нужен бот \u2014 срочно!")
    drawn, _, quoted = card.partition("<blockquote")
    assert "\u2014" not in drawn and "\u2013" not in drawn, drawn
    assert "Бот - срочно" in drawn and "500-1000$" in drawn and "нет ТЗ - риск" in drawn
    assert "Нужен бот \u2014 срочно!" in quoted


def test_an_order_card_says_what_how_much_which_niche_and_where():
    card = _drawn(CARD, ["https://reddit.com/r/forhire/1"],
                  "Hi! Need my <shop> API & tests finished by Friday.")
    assert card.split("\n") == [
        "<b>Допилить REST API магазина</b>",
        "📝 Заказ · 💰 1500$",
        "💻 Разработка: Бэкенд",
        "",
        "Нужно допилить REST API интернет-магазина. Покрыть тестами. Сдать до пятницы.",
        "🛠 Python, FastAPI, PostgreSQL",
        "⚠️ сроки не названы",
        "",
        "👤 @someclient",
        "👽 Reddit · r/forhire · 🕐 29.09 20:28 МСК",
        "",
        "📄 <i>Текст поста:</i>",
        "<blockquote expandable>Hi! Need my &lt;shop&gt; API &amp; tests finished by Friday."
        "</blockquote>",
    ], card
    assert len(card) < 600, "a phone screen, not a page"
    assert "http" not in card, "one link is the button"
    # The time is the bot's clock, and says whose: the card is read in every zone.
    for zone, said in (("Asia/Yekaterinburg", "UTC+5"), ("Asia/Kolkata", "UTC+5:30"),
                       ("America/Bogota", "UTC−5"), ("UTC", "UTC+0")):
        with patched(config, "_tz", ZoneInfo(zone)):
            assert bot._zone() == said and _drawn(CARD).count(f" {said}") == 1, zone
    long = "Нужен разработчик, который допилит REST API интернет-магазина и покроет тестами"
    assert bot._title({"title": long}) == \
        "Нужен разработчик, который допилит REST API интернет-магазина и…", \
        "a long title is cut at a word: it is the line a notification shows"
    assert len(bot._title({"title": "д" * 300})) <= bot.TITLE_CHARS + 1


def test_an_order_with_no_budget_says_so():
    card = _drawn(dict(CARD, budget=None, budget_usd=None))
    assert card.split("\n")[1] == "📝 Заказ · 💰 Бюджет не указан", "no budget is news too"
    rub = _drawn(dict(CARD, budget="50 000 ₽", budget_usd=550, currency="RUB"))
    assert rub.split("\n")[1] == "📝 Заказ · 💰 50 000 ₽ (≈ $550)", "as written, and in dollars"
    # A rate is held against the user's threshold as a month of it: the card
    # says the figure, or «$20/час» past «от $300» reads as a filter broken.
    rate = _drawn(dict(CARD, budget="$20/час", budget_usd=3200, budget_per="hour",
                       currency="USD"))
    assert rate.split("\n")[1] == "📝 Заказ · 💰 $20/час (≈ $3 200/мес)", rate
    yearly = _drawn(dict(CARD, budget="120 000 € в год", budget_usd=10800, budget_per="year",
                         currency="EUR"))
    assert "(≈ $10 800/мес)" in yearly
    assert "≈" not in _drawn(dict(CARD, budget="$2000/мес", budget_usd=2000, budget_per="month",
                                  currency="USD")), "a month in dollars is what is written"
    untitled = _drawn(dict(CARD, title=None, role=None, budget="$100",
                           budget_usd=100)).split("\n")
    assert untitled[:2] == ["<b>Заказ</b>", "💰 $100"], \
        "the section is not said twice under a title that is its name"


def test_a_vacancy_card_says_where_and_how():
    vacancy = dict(CARD, tier="v", section="vacancy", title="Python-разработчик",
                   company="Acme <GmbH>", work_format="hybrid", location="Берлин",
                   budget="5000 €", budget_usd=5400, currency="EUR", budget_per="month")
    lines = _drawn(vacancy, ["https://reddit.com/x"], "We are hiring").split("\n")
    assert lines[:4] == [
        "<b>Python-разработчик</b>",
        # A vacancy's dollars are a month of it, and the card says so: it is
        # the number the salary filter compared.
        "💼 Вакансия · 💵 5000 € (≈ $5 400/мес)",
        f"🏛 Acme &lt;GmbH&gt; · {texts.WORK_FORMATS['hybrid']} · 📍 Берлин",
        "💻 Разработка: Бэкенд",
    ], lines
    assert "💰" not in "\n".join(lines), "a salary under the icon the settings give it"
    unpaid = _drawn(dict(vacancy, budget=None, budget_usd=None, work_format="remote"))
    assert "💵" not in unpaid and "💰" not in unpaid, \
        "a vacancy that names no salary says nothing of it"
    assert unpaid.split("\n")[1] == "💼 Вакансия"
    assert texts.WORK_FORMATS["remote"] in unpaid.split("\n")[2]
    assert "👤 @someclient" in lines, "who posted it"
    assert "👤" not in _drawn(dict(vacancy, client="acme <gmbh>")), \
        "but not the company the card has just named"


def test_a_title_only_vacancy_is_a_compact_card_with_the_link():
    listing = {"tier": "v", "section": "vacancy", "niches": {"design": []},
               "title": "Senior Designer", "company": "Globex", "location": "United Kingdom",
               "title_only": True, "description": "Senior Designer\nGlobex\nUnited Kingdom",
               "source": "mail:li"}
    card = _drawn(listing, ["https://www.linkedin.com/jobs/view/1"])
    lines = card.split("\n")
    assert lines[:4] == ["<b>Senior Designer</b>", "💼 Вакансия",
                         "🏛 Globex · 📍 United Kingdom", "🎨 Дизайн"], lines
    assert texts.TITLE_ONLY in lines and "по кнопке" in texts.TITLE_ONLY, \
        "it says why there is nothing more, and where the rest is"
    assert "<blockquote" not in card, "its words are the title, company and place it shows"
    titles = {"mail:li:77": "LinkedIn · n8n · Remote", "mail:n8n": "n8n · Jobs"}
    with patched(bot, "source_titles", lambda: titles):
        for source in ("mail:li", "mail:li:77"):
            where = bot._where(dict(listing, source=source, posted_at=None))
            assert where == "🟦 LinkedIn", (source, where)
        assert bot._where({"source": "mail:n8n"}) == "📬 n8n · Jobs", "a forum by its name"
    with patched(bot, "source_titles", lambda: {"hn:hiring": "HN · Who is hiring?"}):
        assert bot._where({"source": "hn:hiring"}) == "🟧 Hacker News · Who is hiring?", \
            "the platform named once"
    assert bot._title({"section": "vacancy"}) == "Вакансия" and bot._title({}) == "Заказ", \
        "a card with no title says what it is"
    assert "💰" not in card and "🛠" not in card, "nothing it does not know"
    assert len(lines) <= 12 and len(card) < 400, "compact"
    keyboard = bot._keyboard(1, listing, ["https://www.linkedin.com/jobs/view/1"])
    assert keyboard.inline_keyboard[0][0].url == "https://www.linkedin.com/jobs/view/1", \
        "and the link is the first button"


def test_a_very_long_post_is_cut_to_fit():
    card = _drawn(CARD, [f"https://t.me/c/{i}/1" for i in range(3)], "д" * 9000)
    assert 4000 < bot._units(card) <= 4096, "as much of the post as fits, and no more"
    assert card.endswith("…</blockquote>"), "cut inside the quote, and said so"
    assert card.startswith("<b>Допилить REST API магазина</b>"), "the head is never what goes"
    assert '🔁 Ещё в 2 местах: <a href="https://t.me/c/1/1">закрытый чат</a> · ' \
        '<a href="https://t.me/c/2/1">закрытый чат 2</a>\n' in card, \
        "the first link is the button, the rest are reposts, named by where they are"
    assert '"https://t.me/c/0/1"' not in card, "the post itself is not among its copies"
    assert texts.reposts(1, ["a"]) == "🔁 Ещё в 1 месте: a"
    wide = _drawn(CARD, [], "&<>" * 3000)
    assert wide.endswith("…</blockquote>") and "&amp;&lt;&gt;" in wide, \
        "escaping, which only lengthens it, is measured too"
    emoji = _drawn(CARD, [], "🔥" * 5000)
    assert bot._units(emoji) <= 4096, "an emoji is two of Telegram's characters"
    tiny = _drawn(CARD, [f"https://t.me/c/{i}/1" for i in range(200)], "слово " * 2000)
    assert "<blockquote" not in tiny or tiny.endswith("</blockquote>"), \
        "a quote with no room is left out, never left open"
    looped = _drawn(dict(CARD, title="бот " * 2000))
    assert looped.count("<b>") == looped.count("</b>"), "a runaway title never leaves <b> open"
    gist = _drawn(dict(CARD, description="д" * 9000))
    assert "…" in gist.split("\n")[4] and len(gist.split("\n")[4]) <= bot.GIST_CHARS + 1, \
        "one endless sentence is cut to the gist's length"
    assert "<blockquote expandable>ддд" in gist, \
        "and with no post kept, the retelling it cut is folded whole"


def test_the_button_opens_the_copy_anyone_can_and_the_rest_are_named():
    """A post found in a closed chat and in an open one: the button opens the
    open one, and the other copies are links named by where they lead, never
    by a number. With closed chats alone the card says why the button may
    open nothing."""
    links = ["https://t.me/c/5/1", "https://t.me/jobs_chat/10",
             "https://www.reddit.com/r/forhire/comments/x/", "https://news.ycombinator.com/item?id=1",
             "https://example.org/job/1", "https://t.me/jobs_chat/11"]
    card = _drawn(CARD, links)
    assert bot._keyboard(1, CARD, links).inline_keyboard[0][0].url == links[1], \
        "the first copy anyone can open"
    assert texts.PRIVATE_POST not in card
    names = re.findall(r'<a href="[^"]+">([^<]+)</a>', card)
    assert names == [texts.PRIVATE_CHAT, "r/forhire", "HN"] and "</a> +2\n" in card + "\n", card
    assert "🔁 Ещё в 5 местах: " in card and not any(name.isdigit() for name in names)
    assert bot._link_name(links[5]) == "@jobs_chat" and bot._link_name(links[4]) == "example.org"

    closed = ["https://t.me/c/5/1", "https://t.me/c/6/2"]
    card = _drawn(CARD, closed)
    assert texts.PRIVATE_POST in card.split("\n"), "said, where the button may open nothing"
    assert bot._keyboard(1, CARD, closed).inline_keyboard[0][0].url == closed[0]
    assert bot._keyboard(1, CARD, ["tg://resolve?domain=x"]).inline_keyboard[0][0].url is None, \
        "and what is no web link is no button: Telegram refuses the whole message over one"


def test_a_card_escapes_everything_it_was_told():
    hostile = dict(CARD, title="<b>inject</b>", client="<a href='x'>me</a>",
                   stack=["<i>st", "&"], red_flags=["<u>rf"], description="<script>",
                   niches={"dev": ["<b>"]}, budget="<1$>")
    card = _drawn(hostile, ["https://t.me/c/1/1\"><b>x</b>", "https://t.me/c/2/1"], "<pre>")
    assert "<b>inject" not in card and "&lt;b&gt;inject" in card
    for raw in ("<a href='x'>", "<i>st", "<u>rf", "<script>", "<pre>", "<1$>", '"><b>x'):
        assert raw not in card, raw
    for odd in (1790700000000, "вчера", -5):
        assert "🕐" not in _drawn(dict(CARD, posted_at=odd)), odd
    assert _drawn(dict(CARD, title=None, role="Бэкендер")).startswith("<b>Бэкендер</b>"), \
        "the role only on a card from before there was a title"
    many = _drawn(dict(CARD, stack=list("abcdefg"), red_flags=["x", "y"]))
    assert "🛠 a, b, c, d, e +2" in many and "⚠️ x · y" in many


def test_what_only_an_admin_s_card_says():
    doubtful = _drawn(dict(CARD, tier="b", reject="vacancy"))
    assert "Спорное - подписчикам не уходит" in doubtful and "вакансия" in doubtful, \
        "tier B says why, and /last, the one place it is drawn, why there"
    assert "Спорное" not in _drawn(CARD), "a clean order carries no banner"
    nowhere = dict(CARD, niches={})
    assert "🧩 <i>Без ниши - никому не уходит</i>" in _drawn(nowhere, admin=True).split("\n")
    assert "Без ниши" not in _drawn(nowhere), "a user is never sent one to be told so"
    reposted = _drawn(CARD, [f"https://t.me/c/{i}/1" for i in range(200)])
    assert "🔁 Ещё в 199 местах" in reposted and \
        reposted.count("<a href") == texts.REPOSTS_SHOWN == 3 \
        and f"</a> +{199 - texts.REPOSTS_SHOWN}" in reposted, \
        "a bot's burst is a count, not a wall: the links shown and the rest add up"
    assert "Отписано" not in reposted and "Ops" not in reposted, "no marks, no names"


def test_a_doubtful_card_is_kept_and_counted_and_sent_to_nobody():
    """Tier B — no reject reason, and no verbatim proof of the work — is stored,
    counted `maybe` and drawn by /last for the admins, and never sent: users
    judge a feed by its worst cards. A clean order is never folded into one,
    since it would reach nobody with it; the next clean copy folds into that."""
    source, subscriber = "telegram:-1009191", 4290
    text = "Нужен человек на рассылку в WhatsApp по базе, оплата каждый день."
    reads = iter(["b", "a", "never"])

    async def parse_by_turn(context, candidate, about="", title_only=False):
        kind = next(reads)
        quote = "рассылку в WhatsApp" if kind == "a" else "разработка бота"
        data = dict(ORDER, title="Рассылка в WhatsApp", is_order=True, reject=None,
                    evidence=quote, client="@blaster", niches={"dev": ["automation"]})
        return dict(data, tier=llm.tier(data, candidate))

    sent_to, told = [], []

    async def catch(body):
        told.append(body)
        return True

    saved = llm.parse, notify.deliver, bot.alert, cfg.dry_run, bot._unsent_told
    llm.parse, notify.deliver = parse_by_turn, bot.deliver
    bot.alert, cfg.dry_run, bot._unsent_told = catch, False, None
    try:
        with card_readers(subscriber):
            for n in (1, 2, 3):
                asyncio.run(pipeline._handle(post(source, f"b{n}", text,
                                                  f"https://t.me/c/91/{n}")))
                sent_to += [(chat, body) for chat, body, _ in flush()]
    finally:
        llm.parse, notify.deliver, bot.alert, cfg.dry_run, bot._unsent_told = saved

    first, second, third = (journalled(source, f"b{n}") for n in (1, 2, 3))
    doubtful = store.get_order(first["order_id"])
    assert json.loads(doubtful["payload"])["tier"] == "b", "stored, as a doubtful order"
    assert store.list_deliveries(first["order_id"]) == [], "and sent to nobody"
    assert first["card"]["held"] == "doubtful", "the journal says it was meant, not lost"
    assert told == [], "a card held back on purpose is no card that had nowhere to go"

    assert second["outcome"] == "order" and second["dup"] is None, \
        "the same words read clean are a card of their own, not a link on the held one"
    assert second["stage2"] is not None, "so stage 2 is asked again, not skipped as a repost"
    clean = store.get_order(second["order_id"])
    assert json.loads(clean["payload"])["tier"] == "a"
    assert subscriber in [c for c, _ in sent_to], "and that one goes to the users"
    assert all("Спорное" not in body for _, body in sent_to), "no doubtful card reaches anyone"

    assert third["outcome"] == "dup" and third["dup"]["order"] == second["order_id"], \
        "a third copy folds into the clean card, which went out"
    assert third["dup"].get("before_stage_2"), "before stage 2: no third read"
    assert json.loads(store.get_order(second["order_id"])["links"]) == \
        ["https://t.me/c/91/2", "https://t.me/c/91/3"], \
        "and the order keeps its link, for /last and the cards still to go out"

    today = store.day()
    counted = store.stats_between(today, today)[source]
    assert counted.get("maybe") == 1 and counted.get("orders") == 1, counted
    assert counted.get("dupes") == 1, counted

    # The same rule at the store: a clean order repeats only a clean one, a
    # doubtful one a clean or a doubtful one, a vacancy only a vacancy.
    assert pipeline.FOLDS_INTO == {"a": ("a",), "b": ("a", "b"), "v": ("v",)}
    held = doubtful["text_hash"]
    assert store.order_by_hash(held, cfg.dedup_window, ("a",)) == second["order_id"]
    assert store.order_by_hash(held, cfg.dedup_window, ("b",)) == first["order_id"]
    assert store.order_by_hash(held, cfg.dedup_window, ("v",)) is None

    # /last draws it for the admins, and says nobody else got it.
    admin = Msg(user_id=7)
    drawn = []

    async def draw(chat_id, thread_id, body, markup=None):
        drawn.append(body)

    saved = bot._send
    bot._send = draw
    try:
        asyncio.run(bot.cmd_last(admin, args("10")))
    finally:
        bot._send = saved
    assert any("Спорное - подписчикам не уходит" in body and "Рассылка" in body
               for body in drawn), drawn


def test_destinations_are_the_users_dms():
    with card_readers(777):
        for tier in ("a", "v"):
            payload = dict(MATCHED, tier=tier, section="vacancy" if tier == "v" else "order")
            assert 777 in bot._destinations(payload), tier
            assert all(chat > 0 for chat in bot._destinations(payload)), \
                "a DM, never a group or a topic"
    assert 777 not in bot._destinations(MATCHED)


def test_last_says_where_each_card_went():
    """/last marks what the admins need to see: the doubtful card and the one
    with no niche, held back and why, and for every other card how many users
    have it, are still owed it, and lost it — or that nobody's settings asked
    for it."""
    readers = [4401, 4402, 4403]
    sent = dict(ORDER, **MATCHED, title="Дошла до двоих")
    nobody = dict(ORDER, **MATCHED, title="Никому не подошла")
    doubtful = dict(ORDER, **MATCHED, title="Спорная")
    doubtful["tier"] = "b"
    nicheless = dict(ORDER, **MATCHED, title="Без ниши")
    nicheless["niches"] = {}
    ids = {payload["title"]: store.insert_order(f"last reach {payload['title']}", payload, ["l"])
           for payload in (sent, nobody, doubtful, nicheless)}
    went = ids["Дошла до двоих"]
    store.record_delivery(went, readers[0], 0, 1)
    store.record_delivery(went, readers[1], 0, 2)
    store.outbox_add([readers[2]], batch=f"order:{went}", order_id=went)
    store.outbox_add([4404], batch=f"order:{went}", order_id=went)
    (lost,) = [r["id"] for r in store.conn().execute(
        "SELECT id FROM outbox WHERE order_id = ? AND chat_id = 4404", (went,))]
    store.outbox_lost(lost, "TelegramBadRequest: can't parse entities")
    drawn = {}

    async def catch(chat_id, thread_id, text, markup=None):
        drawn[text.split("</b>")[0].removeprefix("<b>")] = text.split("\n")
        return object()

    try:
        with patched(bot, "_send", catch):
            asyncio.run(bot.cmd_last(Msg(user_id=7), args("4")))
        assert "📤 получили 2 · в очереди 1 · ⚠️ не доставлено 1" in drawn["Дошла до двоих"]
        assert "📭 <i>Никому не подошло</i>" in drawn["Никому не подошла"]
        assert any("Спорное - подписчикам не уходит" in line for line in drawn["Спорная"])
        assert not any(line.startswith(("📤", "📭")) for line in drawn["Спорная"]), \
            "a card held back on purpose says why, not that it reached nobody"
        assert "🧩 <i>Без ниши - никому не уходит</i>" in drawn["Без ниши"]
        assert drawn["Дошла до двоих"][1].startswith("📝 Заказ"), "under the tags"
    finally:
        store.conn().execute("DELETE FROM outbox WHERE order_id = ?", (went,))
        store.conn().execute("DELETE FROM deliveries WHERE order_id = ?", (went,))
        store.conn().commit()
