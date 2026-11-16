"""Cards: what one says, its buttons, pitches and where it goes.

Run through test_pipeline.py at the repo root.
"""

import asyncio
import json
import os
from datetime import datetime

from src.tgparser.core import config, dedup, llm, notify, pipeline, store
from src.tgparser.core.config import cfg
from src.tgparser.delivery import telegram as bot
from tests.helpers import (
    BOT_ORDER,
    ORDER,
    OTHER,
    SHOP_ORDER,
    Msg,
    args,
    journalled,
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

    assert answers == ["Эта кнопка больше не работает."] * 2, answers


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
    """Routed through the real dispatcher, like the stale button: the filter, the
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
        if chat_id == 4241:
            store.pitch(order_id, {"by": 5, "name": "Ops", "at": store.now()})
        return type("Sent", (), {"message_id": chat_id + 1000})()

    fake = FakeBot(token=os.environ["BOT_TOKEN"])
    saved = bot.bot, bot._send, bot._destinations, cfg.dry_run
    bot.bot, bot._send, cfg.dry_run = fake, send, False
    bot._destinations = lambda tier="a": [(4241, 0), (4242, 0)]
    try:
        asyncio.run(bot.deliver(order_id, dict(OTHER, source="reddit:race"), ["l"]))
        asyncio.run(fake.session.close())
    finally:
        bot.bot, bot._send, bot._destinations, cfg.dry_run = saved
        store.conn().execute("DELETE FROM stats WHERE source = 'reddit:race'")
        store.conn().commit()
    assert {(c, m) for c, m, _ in edits} == {(4241, 5241), (4242, 5242)}, edits
    assert all("📨 Отписано: Ops" in text for *_, text in edits), "every copy shows the mark"


def test_card_buttons():
    # A payload an older version stored with its drafted reply draws no
    # button for it: there is nothing behind one now.
    buttons = bot._keyboard(42, dict(ORDER, reply="Привет!"), ["https://t.me/chat1/10"])
    (post,) = buttons.inline_keyboard[0]
    assert (post.text, post.url) == ("🔗 Пост", "https://t.me/chat1/10"), \
        "the post, and no link to its text: the bot no longer sends one"
    (pitch,) = buttons.inline_keyboard[1]
    assert (pitch.text, pitch.callback_data) == ("📨 Отписал", "pitch:42:1"), \
        "«Отписал» on a row of its own, under what a card is opened for"
    assert [[b.text for b in row] for row in bot._keyboard(42, ORDER, ["l"]).inline_keyboard] \
        == [["📨 Отписал"]], "a link Telegram would refuse is left out"
    marked = bot._keyboard(42, ORDER, [], {"by": 5, "name": "Ops", "at": 1}).inline_keyboard
    assert (marked[-1][0].text, marked[-1][0].callback_data) == ("✅ Отписано", "pitch:42:0"), \
        "a marked card says so on the button, which offers to take it back"
    assert bot._keyboard(0, ORDER, []) is None, "and nothing to mark without an order"


def test_vacancies_reach_the_dm_subscribers():
    """A staff vacancy in IT is a card of its own, «💼 Вакансия», and goes to
    every DM subscriber, as an order does: there are no group feeds, and until
    cards are matched to each user's settings everyone gets every card."""
    assert "vacancy" not in llm.DROP_REASONS, "delivered, out of the box"
    assert "Also yes for a vacancy" in llm.CLASSIFY_PROMPT, "so stage 1 lets them through"
    store.add_subscriber(4243)
    try:
        assert (4243, 0) in bot._destinations("v")
        assert bot._destinations("v") == bot._destinations("a"), "the same people as an order"

        card = bot.render(dict(ORDER, title="Python-разработчик в офис", tier="v",
                               reject="vacancy"), [])
        assert card.startswith("💼 <b>Вакансия · Python-разработчик в офис</b>"), card
        assert "Спорное" not in card

        source = "telegram:-1006"
        sent = []

        async def fake_parse(context, candidate, about=""):
            data = dict(ORDER, title="Go-разработчик в штат", reject="vacancy", is_order=True,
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
        same = dict(ORDER, title="Go-разработчик в штат", is_order=True,
                    description="Ищем Go-разработчика в штат, офис в Берлине, оклад.")
        folded = []

        async def refresh(order_id, payload, links):
            folded.append(order_id)

        saved = notify.deliver, notify.refresh
        notify.deliver, notify.refresh = deliver, refresh
        try:
            for tier, n in (("a", "v2"), ("v", "v3")):
                asyncio.run(pipeline._publish(
                    dict(same, tier=tier, reject="vacancy" if tier == "v" else None),
                    post(source, n, text, f"l{n}"), dedup.fingerprint(text)))
        finally:
            notify.deliver, notify.refresh = saved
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

        saved = llm.parse, notify.deliver, notify.refresh
        llm.parse, notify.deliver, notify.refresh = parse_by_turn, deliver, refresh
        try:
            asyncio.run(pipeline._handle(post(source, "r1", words, "lr1")))
            asyncio.run(pipeline._handle(post("telegram:-1007", "r2", words, "lr2")))
        finally:
            llm.parse, notify.deliver, notify.refresh = saved
        assert [p["tier"] for p in sent[2:]] == ["v", "a"], \
            "a verbatim copy read as an order is not folded into the vacancy before stage 2"

        # Through the bot itself: the card reaches every DM subscriber.
        sent_to, told = [], []

        async def fake_send(chat_id, thread_id, text, markup=None):
            sent_to.append((chat_id, thread_id, text))
            return type("M", (), {"message_id": len(sent_to)})()

        async def catch(text):
            told.append(text)

        vacancy = dict(ORDER, title="Go-разработчик в штат", tier="v", reject="vacancy")
        saved = bot._send, bot.alert, cfg.dry_run, bot._unsent_told, store.list_subscribers
        bot._send, bot.alert, cfg.dry_run, bot._unsent_told = fake_send, catch, False, None
        try:
            asyncio.run(bot.deliver(10**9, vacancy, ["l"]))
            assert [(c, t) for c, t, _ in sent_to] == [(u, 0) for u in store.list_subscribers()]
            assert 4243 in [c for c, _, _ in sent_to], "a subscriber gets the vacancy in DM"
            assert sent_to[0][2].startswith("💼 <b>Вакансия · Go-разработчик в штат</b>")
            assert told == [], "it went somewhere: nothing to tell"
            store.list_subscribers = list
            for n in (1, 2):
                asyncio.run(bot.deliver(10**9 + n, vacancy, ["l"]))
        finally:
            bot._send, bot.alert, cfg.dry_run, bot._unsent_told, store.list_subscribers = saved
        assert len(told) == 1 and "/start" in told[0] and "/bind" not in told[0], \
            "a card that reaches nobody is said to the admins, once a day"
    finally:
        store.remove_subscriber(4243)


def test_vacancies_in_russia_or_belarus_are_marked_and_reach_the_dm_subscribers():
    """A vacancy hired in Russia or Belarus is headed with the country, and
    goes where every other card goes: the DM subscribers. Kazakhstan and orders
    are untouched."""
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
            "rubles decide only when no country is named: Kazakhstan's is not marked"
        order = parsed(country="RU", reject=None, budget="30 000 ₽",
                       dev_evidence="Ищем Python-разработчика")
        assert order["tier"] == "a" and "market" not in order, "orders are not touched"
    finally:
        llm._json_call = saved

    store.add_subscriber(4243)
    sent = []

    async def fake_send(chat_id, thread_id, text, markup=None):
        sent.append((chat_id, text))
        return type("M", (), {"message_id": len(sent)})()

    saved = bot._send, cfg.dry_run
    bot._send, cfg.dry_run = fake_send, False
    try:
        vacancy = dict(ORDER, title="Python-разработчик", tier="v", reject="vacancy")
        asyncio.run(bot.deliver(10**9 + 10, dict(vacancy, market="РФ"), ["l"]))
        chats = [c for c, _ in sent]
        assert 4243 in chats and chats == store.list_subscribers(), "every DM subscriber"
        assert sent[0][1].startswith("💼 <b>Вакансия · РФ · Python-разработчик</b>"), sent[0][1]
        del sent[:]
        asyncio.run(bot.deliver(10**9 + 11, vacancy, ["l"]))
        assert [c for c, _ in sent] == store.list_subscribers(), "and any other vacancy alike"
    finally:
        bot._send, cfg.dry_run = saved
        store.remove_subscriber(4243)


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
    looped = bot.render(dict(ORDER, title="бот " * 2000), [])
    assert looped.count("<b>") == looped.count("</b>"), "a runaway title never leaves <b> open"
    for odd in (1790700000000, "вчера", -5):
        assert "🕐" not in bot.render(dict(ORDER, posted_at=odd), []), odd

    escaped = bot.render(dict(ORDER, role="<b>inject</b>"), [])
    assert "&lt;b&gt;inject" in escaped, "user text must be HTML-escaped"

    doubtful = bot.render(dict(ORDER, tier="b", reject="vacancy"), [])
    assert "Спорное" in doubtful and "вакансия" in doubtful, "tier B must say why"
    assert "подписчикам не уходит" in doubtful, "and /last, the one place it is drawn, why there"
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


def test_a_doubtful_card_is_kept_and_counted_and_sent_to_nobody():
    """Tier B — no reject reason, and no verbatim proof of the work — is stored,
    counted `maybe` and drawn by /last for the admins, and never sent: users
    judge a feed by its worst cards. A clean order is never folded into one,
    since it would reach nobody with it; the next clean copy folds into that."""
    source, subscriber = "telegram:-1009191", 4290
    text = "Нужен человек на рассылку в WhatsApp по базе, оплата каждый день."
    reads = iter(["b", "a", "never"])

    async def parse_by_turn(context, candidate, about=""):
        kind = next(reads)
        quote = "рассылку в WhatsApp" if kind == "a" else "разработка бота"
        data = dict(ORDER, title="Рассылка в WhatsApp", is_order=True, reject=None,
                    dev_evidence=quote, client="@blaster")
        return dict(data, tier=llm.tier(data, candidate))

    sent_to, told, redrawn = [], [], []

    async def fake_send(chat_id, thread_id, body, markup=None):
        sent_to.append((chat_id, body))
        return type("M", (), {"message_id": len(sent_to)})()

    async def refresh(order_id, payload, links):
        redrawn.append(order_id)

    async def catch(body):
        told.append(body)

    store.add_subscriber(subscriber)
    saved = (llm.parse, notify.deliver, notify.refresh, bot._send, bot.alert, cfg.dry_run,
             bot._unsent_told)
    llm.parse, notify.deliver, notify.refresh = parse_by_turn, bot.deliver, refresh
    bot._send, bot.alert, cfg.dry_run, bot._unsent_told = fake_send, catch, False, None
    try:
        for n in (1, 2, 3):
            asyncio.run(pipeline._handle(post(source, f"b{n}", text, f"https://t.me/c/91/{n}")))
    finally:
        (llm.parse, notify.deliver, notify.refresh, bot._send, bot.alert, cfg.dry_run,
         bot._unsent_told) = saved
        store.remove_subscriber(subscriber)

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
    assert subscriber in [c for c, _ in sent_to], "and that one goes to the subscribers"
    assert all("Спорное" not in body for _, body in sent_to), "no doubtful card reaches anyone"

    assert third["outcome"] == "dup" and third["dup"]["order"] == second["order_id"], \
        "a third copy folds into the clean card, which went out"
    assert third["dup"].get("before_stage_2"), "before stage 2: no third read"
    assert redrawn == [second["order_id"]], "and its card gets the new link"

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
    assert any("Спорное — подписчикам не уходит" in body and "Рассылка" in body
               for body in drawn), drawn


def test_destinations_are_the_dm_subscribers():
    store.add_subscriber(777)
    try:
        for tier in ("a", "v"):
            assert (777, 0) in bot._destinations(tier), tier
            assert all(chat > 0 and thread == 0 for chat, thread in bot._destinations(tier)), \
                "a DM, never a group or a topic"
    finally:
        store.remove_subscriber(777)
    assert (777, 0) not in bot._destinations()
