"""The owner's view: /users, /user, /ban, /unban, /plan, /broadcast, the
users and their cards at the top of /stats and of the recap, which goes to
the admins alone.

Run through test_pipeline.py at the repo root.
"""

import asyncio
import contextlib
import json
import sqlite3
import tempfile
import time
from collections import defaultdict
from itertools import pairwise

from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
)
from aiogram.methods import SendMessage
from aiogram.types import MessageEntity

from src.tgparser.core import niches as catalog
from src.tgparser.core import store, users
from src.tgparser.core.config import cfg
from src.tgparser.delivery import account, outbox, texts
from src.tgparser.delivery import telegram as bot
from tests.helpers import (
    MATCHED,
    ORDER,
    FakeClock,
    Msg,
    Phone,
    args,
    everything,
    flush,
    forget_users,
    gibberish,
    nobody,
    other_database,
    patched,
    set_up,
)

ADMIN = 7
METHOD = SendMessage(chat_id=1, text="x")
# The owner's commands, each with an argument it would take.
OWNER_COMMANDS = ("/users", "/user 1", "/ban 1", "/unban 1", "/plan 1 free",
                  "/broadcast Привет")
LABEL = {n.key: f"{n.icon} {n.label}" for n in catalog.CATALOG}


@contextlib.contextmanager
def alone():
    """The users, their numbers and the counters of this check only: what
    the checks before it left is set aside, and put back after."""
    db = store.conn()
    tables = ("users", "user_days", "stats", "outbox", "broadcasts")
    saved = {t: db.execute(f"SELECT * FROM {t}").fetchall() for t in tables}
    for t in tables:
        db.execute(f"DELETE FROM {t}")
    db.commit()
    try:
        yield
    finally:
        for t in tables:
            db.execute(f"DELETE FROM {t}")
            if rows := saved[t]:
                db.executemany(f"INSERT INTO {t} VALUES ({','.join('?' * len(rows[0]))})",
                               [tuple(r) for r in rows])
        db.commit()


def _user(user_id: int, joined_day: int, *, name: str, username: str | None = None,
          settings: users.Settings | None = None, **flags: bool) -> None:
    """A user who joined `joined_day` days ago (0: today), an hour into it,
    or a second into today, with these flags."""
    start, _ = store.day_span(store.day(-joined_day), store.day(-joined_day))
    at = int(start) + (user_id % 10 if joined_day == 0 else 3600)
    db = store.conn()
    db.execute("INSERT INTO users (user_id, name, username, joined, active, settings, plan)"
               " VALUES (?,?,?,?,?,?,'free')",
               (user_id, name, username, at, at, (settings or users.Settings()).to_json()))
    for flag, on in flags.items():
        db.execute(f"UPDATE users SET {flag} = ? WHERE user_id = ?", (int(on), user_id))
    db.commit()


def _days(user_id: int, ago: int, **kinds: int) -> None:
    """What delivery, «Отписал» and the gate would have written to a user's
    own numbers `ago` days ago; `cards_order=2` is `cards:order`, and
    `cards_niche_dev=1` is `cards:niche:dev`."""
    store.conn().executemany(
        "INSERT INTO user_days (user_id, day, kind, n) VALUES (?,?,?,?)",
        [(user_id, store.day(-ago), kind.replace("_niche_", ":niche:").replace("_", ":"), n)
         for kind, n in kinds.items()])
    store.conn().commit()


def _fixture() -> None:
    """Seven users in every state, and a week of their numbers:

    9101 Анна     joined today, set up for everything, 3 cards and the bot used today
    9102 Борис    3 days ago, orders in development; 2 cards 2 days ago, one marked
    9103 Вера     10 days ago, vacancies in design, paused; 5 cards 10 days ago
    9104 Глеб     20 days ago, set up, stopped
    9105 Дина     today, not set up
    9106 Егор     5 days ago, vacancies in design; a card a day ago, then blocked the bot
    9107 Жанна    40 days ago, set up, banned
    """
    dev = users.Settings(sections=["order"], niches={"dev": users.ALL})
    design = users.Settings(sections=["vacancy"], niches={"design": ["ui"]})
    _user(9101, 0, name="Анна", username="anna", settings=everything(), set_up=True)
    _user(9102, 3, name="Борис", username="boris", settings=dev, set_up=True)
    _user(9103, 10, name="Вера", settings=design, set_up=True, paused=True)
    _user(9104, 20, name="Глеб", settings=dev, set_up=True, stopped=True)
    _user(9105, 0, name="Дина <b>")
    _user(9106, 5, name="Егор", settings=design, set_up=True, reachable=False)
    _user(9107, 40, name="Жанна", settings=dev, set_up=True, banned=True)
    _days(9101, 0, used=1, cards=3, cards_order=2, cards_vacancy=1, cards_niche_dev=2,
          cards_niche_video=1)
    _days(9102, 2, cards=2, cards_order=2, cards_niche_dev=2)
    _days(9102, 1, used=1, pitched=1, pitched_order=1, pitched_niche_dev=1)
    _days(9103, 10, used=1, cards=5, cards_vacancy=5, cards_niche_design=5)
    _days(9106, 1, cards=1, cards_vacancy=1, cards_niche_design=1)


# --- /users and the product block ---------------------------------------------

def test_users_counts_every_user_of_a_fixture():
    with alone():
        _fixture()
        m = Msg(user_id=ADMIN)
        asyncio.run(bot.cmd_users(m))
        (text,) = m.replies
    lines = text.split("\n")
    assert lines[:7] == [
        "👥 <b>Пользователи</b>", "",
        "Всего <b>7</b>: настроили ленту 6, не настроили 1",
        "Новых: сегодня 2, за 7 дней 4 (настроили 3)",
        "Активных за 7 дней: 3 — получили карточку или пользовались ботом",
        "✅ Получают карточки: 2",
        "⏸ на паузе 1 · ⏹ остановили 1 · 📵 заблокировали бота 1 · 🚫 забанены 1",
    ], lines
    # Анна and Борис get cards: both chose orders, Анна vacancies too; both
    # development, Анна every niche.
    spread = lines.index("<b>Что выбрали</b> те, кто получает карточки:")
    assert lines[spread + 1:spread + 5] == [
        "📝 Заказы 2 · 💼 Вакансии 1",
        f"{LABEL['dev']} 2 · {LABEL['design']} 1 · {LABEL['video']} 1",
        "💰 Бюджет: любой 2",
        "💵 Зарплата: любая 1",
    ], lines
    assert lines[-1] == "Ещё: /users тихие · /users топ"
    latest = lines.index("<b>Последние 7</b>")
    assert [line.split(" · ")[1] for line in lines[latest + 1:latest + 8]] == [
        f"<code>{i}</code>" for i in (9105, 9101, 9102, 9106, 9103, 9104, 9107)
    ], "newest first"
    assert lines[latest + 1].startswith("• Дина &lt;b&gt; · ") and \
        lines[latest + 1].endswith("⏳ не настроил(а) ленту"), "a name is escaped"
    assert lines[latest + 2].startswith("• Анна @anna · ") and \
        lines[latest + 2].endswith("✅ получает карточки")
    assert lines[latest + 4].endswith("📵 заблокировал(а) бота")
    assert lines[latest + 5].endswith("⏸ на паузе") and lines[latest + 7].endswith("🚫 забанен(а)")
    assert len(text) < 4096


# The fixture's users as they are now, whatever the period.
NOW = ("Сейчас: получают карточки 2 · ⏸ на паузе 1 · ⏹ остановили 1 · 📵 заблокировали бота 1"
       " · 🚫 забанены 1")


def test_the_product_block_of_stats_counts_the_fixture():
    sent = []

    async def rich(chat_id, thread_id, blocks):
        sent.append(bot._plain(blocks))

    with alone(), patched(bot, "_send_rich", rich):
        _fixture()
        # What the outbox and the feeds counted over the week: a card given
        # up on, under its feed; another message given up on; three dropped.
        for ago, source, kind, n in ((1, "telegram:-1009100", "undelivered", 1),
                                     (1, store.GLOBAL, "delivery:lost", 2),
                                     (2, store.GLOBAL, "delivery:skipped", 3),
                                     (9, store.GLOBAL, "delivery:skipped", 50),
                                     # Who left and who came back: two paused
                                     # yesterday, one stopped, one blocked the
                                     # bot, one came back today; a week before,
                                     # five paused.
                                     (1, store.GLOBAL, "user:paused", 2),
                                     (2, store.GLOBAL, "user:stopped", 1),
                                     (3, store.GLOBAL, "user:unreachable", 1),
                                     (0, store.GLOBAL, "user:resumed", 1),
                                     (9, store.GLOBAL, "user:paused", 5),
                                     # How long the week's cards took: four
                                     # from Telegram, two of them inside a
                                     # minute and one past six hours; two of
                                     # Reddit's within the hour. And what the
                                     # users typed.
                                     (1, store.GLOBAL, "lag:telegram:1m", 2),
                                     (1, store.GLOBAL, "lag:telegram:15m", 1),
                                     (2, store.GLOBAL, "lag:telegram:late", 1),
                                     (2, store.GLOBAL, "lag:reddit:1h", 2),
                                     (9, store.GLOBAL, "lag:reddit:late", 40),
                                     (1, store.GLOBAL, "cmd:start", 4),
                                     (2, store.GLOBAL, "cmd:me", 2),
                                     (9, store.GLOBAL, "cmd:me", 30)):
            store.conn().execute("INSERT INTO stats VALUES (?,?,?,?)",
                                 (store.day(-ago), source, kind, n))
        store.conn().commit()
        asyncio.run(bot.cmd_stats(Msg(user_id=ADMIN), args("7")))
        week = sent[0]
        sent.clear()
        asyncio.run(bot.cmd_stats(Msg(user_id=ADMIN), args("")))
        today = sent[0]
    assert week.split("\n") == [
        "Пользователи · Статистика за 7 дн.",
        "Пользователи: всего 7 · новых 4 (настроили 3) · активных 3 · получали карточки 3",
        NOW,
        ("За период: ⏸ поставили на паузу 2 · ⏹ остановили бота 1 · 📵 заблокировали бота 1"
         " · ▶️ включили снова 1"),
        # Four came, three have set up: the one who has not saw the sections
        # and no further, and nobody dropped out between the steps after.
        "Настройка новых: /start 4 → разделы 3 → готово 3 (75 %)",
        "Команды: /start 4 · /me 2",
        "Карточки · Получено · Отписал · Доля",
        "Всего · 6 · 1 · 17 %",
        "📝 Заказы · 4 · 1 · 25 %",
        "💼 Вакансии · 2 · 0 · 0 %",
        f"{LABEL['dev']} · 4 · 1 · 25 %",
        f"{LABEL['design']} · 1 · 0 · 0 %",
        f"{LABEL['video']} · 1 · 0 · 0 %",
        # Анна got 3, Борис 2, Егор 1. Nobody's feed was on all week and empty.
        "На пользователя: медиана 2, максимум 3 · тихих 0",
        "Скорость · Карточек · ≤5 мин · ≤1 ч · ≤6 ч",
        "Все · 6 · 33 % · 83 % · 83 %",
        "💬 Telegram · 4 · 50 % · 75 % · 75 %",
        "👽 Reddit · 2 · 0 % · 100 % · 100 %",
        "⚠️ Не доставлено: карточек 1 · других сообщений 1",
        ("Пропущено: 3 — получатель с тех пор на паузе, остановил бота, забанен или "
         "заблокировал его"),
        ("Активные — получили карточку или пользовались ботом. «Отписал» — сколько раз нажали"
         " за эти дни, доля — от карточек за эти же дни. Карточка считается в нишах получателя,"
         " так что по нишам сумма бывает больше. Скорость — от публикации поста до карточки"
         " у получателя. Удержание по неделям — /stats когорты."),
    ], week
    # Today alone: Анна and Дина came, Анна got three cards and used the bot.
    assert today.split("\n")[1:9] == [
        "Пользователи: всего 7 · новых 2 (настроили 1) · активных 1 · получали карточки 1",
        NOW,
        ("За период: ⏸ поставили на паузу 0 · ⏹ остановили бота 0 · 📵 заблокировали бота 0"
         " · ▶️ включили снова 1"),
        "Настройка новых: /start 2 → разделы 1 → готово 1 (50 %)",
        "Карточки · Получено · Отписал · Доля",
        "Всего · 3 · 0 · 0 %",
        "📝 Заказы · 2 · 0 · 0 %",
        "💼 Вакансии · 1 · 0 · 0 %",
    ], today
    assert "На пользователя: медиана 3, максимум 3 · тихих 0" in today
    assert "Не доставлено" not in today and "Пропущено" not in today
    assert "Скорость" not in today and "Команды" not in today, "nothing counted, nothing said"
    assert sent[1].startswith("Статистика за сегодня"), "the totals come after it, as before"


def test_a_period_with_no_cards_says_so():
    product = {"users": dict.fromkeys(("total", "new", "new_set_up", "active", "got_cards",
                                        "gets_cards", "set_up"), 0),
               "cards": {}, "delivery": {}, "undelivered": 0}
    text = bot._plain(bot.render_product("Итоги", product))
    assert "Карточек за период не было." in text and "Доля" not in text
    assert "новых 0 ·" in text and "настроили" not in text
    assert "Настройка новых" not in text and "На пользователя" not in text


def test_the_setup_funnel_counts_how_far_each_new_user_got():
    """Every setup screen a new user sees is the furthest step they reached;
    the funnel counts the period's new users at each, and one who has set up
    counts as through them all, whenever they did."""
    def steps() -> list[int]:
        return store.setup_funnel(store.day(), store.day())

    with alone(), nobody(9201, 9202, 9203, 9204):
        assert steps() == [0] * len(users.STEPS)
        assert len(texts.SETUP_STEPS) == len(users.STEPS) and users.DONE_STEP == 6
        assert set(account.STEP_OF.values()) == set(range(len(users.STEPS)))

        only_start = Phone(9201)
        only_start.send("/start")
        assert steps() == [1, 0, 0, 0, 0, 0, 0]

        niches = Phone(9202)
        niches.send("/start")
        niches.tap(texts.START)
        niches.tap("📝 Заказы")
        niches.tap(texts.NEXT)
        assert store.user(9202).reached == 2 and steps() == [2, 1, 1, 0, 0, 0, 0]
        niches.tap(texts.BACK)
        assert store.user(9202).reached == 2, "going back takes nothing back"

        done = Phone(9203)
        done.send("/start")
        done.tap(texts.START)
        done.tap("💼 Вакансии")
        done.tap(texts.NEXT)
        done.tap("🎨 Дизайн")
        for at in (3, 4, 4, 4, 5):   # the sub-niches, three filters, the summary
            done.tap(texts.NEXT)
            assert store.user(9203).reached == at
        done.tap(texts.DONE)
        assert store.user(9203).reached == users.DONE_STEP
        assert steps() == [3, 2, 2, 1, 1, 1, 1]
        # A part of the settings opened after setup is no step of it.
        done.send("/settings")
        done.tap(texts.PARTS["sec"])
        assert store.user(9203).reached == users.DONE_STEP

        # Set up before the steps were kept: through every one of them.
        _user(9204, 0, name="Давний", settings=everything(), set_up=True)
        assert store.user(9204).reached == 0 and steps() == [4, 3, 3, 2, 2, 2, 2]
        assert bot._funnel(steps()) == "/start 4 → разделы 3 → направления 2 → готово 2 (50 %)", \
            "a step nobody dropped out before is left out"
        assert bot._funnel([5, 5, 5, 5, 5, 5, 5]) == "/start 5 → готово 5 (100 %)"

        # /user says where someone who has not finished stopped.
        m = Msg(user_id=ADMIN)
        asyncio.run(bot.cmd_user(m, args("9202")))
        assert "Настройку бросил(а) на шаге «ниши»" in m.replies[0]
        for user_id in (9201, 9203):
            m = Msg(user_id=ADMIN)
            asyncio.run(bot.cmd_user(m, args(str(user_id))))
            assert "бросил" not in m.replies[0], user_id


def test_a_database_from_before_the_funnel_gains_the_step():
    """`users.reached` is added to a table that has none, every row at 0."""
    with tempfile.TemporaryDirectory() as tmp:
        path = f"{tmp}/old.db"
        old = sqlite3.connect(path)
        old.execute("CREATE TABLE users (user_id INTEGER PRIMARY KEY, name TEXT, username TEXT,"
                    " joined INTEGER NOT NULL, active INTEGER NOT NULL,"
                    " settings TEXT NOT NULL DEFAULT '{}', set_up INTEGER NOT NULL DEFAULT 0,"
                    " paused INTEGER NOT NULL DEFAULT 0, stopped INTEGER NOT NULL DEFAULT 0,"
                    " banned INTEGER NOT NULL DEFAULT 0, reachable INTEGER NOT NULL DEFAULT 1,"
                    " plan TEXT NOT NULL DEFAULT 'free', legacy INTEGER NOT NULL DEFAULT 0,"
                    " invited INTEGER)")
        old.execute("INSERT INTO users (user_id, joined, active, set_up) VALUES (1, ?, ?, 1)",
                    (int(time.time()), int(time.time())))
        old.commit()
        old.close()
        with other_database(path):
            assert store.user(1).reached == 0 and store.user(1).set_up
            assert store.setup_funnel(store.day(), store.day())[-1] == 1
            store.setup_step(1, 3)
            store.setup_step(1, 2)
            assert store.user(1).reached == 3, "the furthest, never back"


def test_a_delivered_card_counts_how_long_it_took():
    """From the post's own time to the reader's chat, by the place it came
    from; the first cards after setup, a day old on purpose, are not counted,
    nor is a post that names no time."""
    today = store.day()

    def lag() -> dict:
        return store.lag_stats(today, today)

    for seconds, bucket in ((0, "1m"), (60, "1m"), (61, "5m"), (900, "15m"), (3599, "1h"),
                            (6 * 3600, "6h"), (6 * 3600 + 1, "late"), (10 ** 6, "late")):
        assert store.lag_kind("hn", seconds) == f"lag:hn:{bucket}", seconds
    reader = 9210
    with alone(), nobody(reader), patched(cfg, "dry_run", False):
        set_up(reader)
        now = time.time()
        for n, (source, posted) in enumerate((
                ("telegram:-1009210", now - 20), ("reddit:forhire", now - 1200),
                ("mail:li:7", now - 86400), ("mail:n8n", None),
                ("hn:1", now * 1000))):   # milliseconds: no time to count by
            payload = dict(MATCHED, title=f"Заказ {n}", source=source, posted_at=posted)
            order_id = store.insert_order(f"lag fixture {n} {gibberish(n)}", payload, ["l"])
            asyncio.run(bot.deliver(order_id, payload, ["l"]))
        assert len([c for c, _, _ in flush() if c == reader]) == 5
        assert lag() == {"telegram": {"1m": 1}, "reddit": {"1h": 1}, "linkedin": {"late": 1}}, lag()
        assert store.user_numbers(reader, today, today)["cards"] == 5, "cards all the same"

        # The same posts as the first cards of someone who has just set up.
        store.conn().execute("DELETE FROM deliveries WHERE chat_id = ?", (reader,))
        store.conn().commit()
        before = lag()
        asyncio.run(bot._sample(store.user(reader)))
        assert [c for c, _, _ in flush() if c == reader], "they were sent"
        assert lag() == before, "and are no measure of the feed's speed"


def test_the_users_own_commands_are_counted_as_they_are_sent():
    today = store.day()
    with alone(), nobody(9220):
        phone = Phone(9220)
        phone.send("/start")
        phone.send("/me")
        phone.send("/ME")
        phone.send("/help now")
        phone.send("/nonsense")
        phone.send("просто текст")
        phone.send("/users")           # an admin's command, from a user: not theirs to count
        group = Phone(9220, chat_type="group")
        group.send("/help")
        assert store.command_stats(today, today) == {"start": 1, "me": 2, "help": 1}
        store.ban(9220)
        phone.send("/me")
        assert store.command_stats(today, today)["me"] == 2, "a banned user's is turned away"


def test_users_lists_the_quiet_and_the_ones_who_answer_most():
    def ask(what: str) -> str:
        m = Msg(user_id=ADMIN)
        asyncio.run(bot.cmd_users(m, args(what)))
        (text,) = m.replies
        return text

    with alone():
        assert "Тихих нет" in ask("тихие") and "никому не приходило" in ask("топ")
        _fixture()
        week, today = store.day(-6), store.day()
        # Two more whose feed is on: one here a month with nothing all week,
        # one with nothing who came the day before yesterday.
        _user(9108, 30, name="Зоя", username="zoya", set_up=True,
              settings=users.Settings(sections=["order"], niches={"video": ["shorts"]},
                                      min_budget_usd=1000, show_no_budget=False,
                                      exclude_countries=["RU"], exclude_currencies=["RUB"]))
        _user(9109, 2, name="Игорь", set_up=True,
              settings=users.Settings(sections=["vacancy"], niches={"dev": users.ALL},
                                      min_salary_usd=2000, show_no_salary=False,
                                      exclude_formats=["office", "hybrid"]))
        _days(9108, 20, cards=4, cards_order=4)
        assert [u.id for u in store.quiet_users(week, today)] == [9108], \
            "on all week and empty; the newcomer has not had a week yet"
        assert [u.id for u in store.quiet_users(store.day(-1), today)] == [9108, 9102, 9109], \
            "over two days: Борис's cards were before them, and Игорь was here by then"
        quiet = ask("тихие").split("\n")
        assert quiet[0] == "🔇 <b>Тихие — 1</b>" and "/user" in quiet[1]
        assert quiet[3].startswith("• Зоя @zoya · <code>9108</code> · с ")

        assert store.card_spread(week, today) == [1, 2, 3]
        assert store.flooded(week, today, 3) == 1 and store.flooded(week, today, 4) == 0
        assert [(u.id, cards, marks) for u, cards, marks in store.top_users(week, today, 10)] == [
            (9102, 2, 1), (9101, 3, 0), (9106, 1, 0)]
        top = ask("топ").split("\n")
        assert top[0] == "🏆 <b>Кто больше откликался за 7 дней</b>"
        assert top[2:] == ["1. Борис @boris · <code>9102</code> · 📨 1 · 2 карточки",
                           "2. Анна @anna · <code>9101</code> · 📨 0 · 3 карточки",
                           "3. Егор · <code>9106</code> · 📨 0 · 1 карточка"]
        assert ask("что-то") == texts.USERS_USAGE

        # And how the four who get cards set their filters.
        lines = ask("").split("\n")
        at = lines.index("💰 Бюджет: любой 2 · от $1 000 1 · скрывают «без бюджета» 1")
        assert lines[at + 1:at + 4] == [
            "💵 Зарплата: любая 1 · от $2 000 1 · скрывают «без зарплаты» 1",
            "🏠 Не берут формат: офис 1 · гибрид 1",
            "🚫 Исключили: Россия 1"], lines
        # The product block of the week says the quiet one, and where to look.
        product = bot._plain(bot.render_product("Итоги", bot.product_numbers(week, today, {})))
        assert "тихих 1" in product and "/users тихие" in product
        day = bot._plain(bot.render_product("Итоги", bot.product_numbers(today, today, {})))
        assert "тихих 1" in day, "a day's report still looks a week back for a quiet feed"
        assert bot._quiet_days(today, today) == (week, today)
        assert bot._quiet_days(store.day(-29), today) == (store.day(-29), today)


def test_cohorts_follow_each_week_s_users_into_the_weeks_after():
    def week(rows: list[dict], back: int) -> dict:
        return rows[len(rows) - 1 - back]

    with alone():
        # This week: one came and set up. Two weeks ago: three came, two set
        # up; one was active on their days 7–13, one stopped since. Six weeks
        # ago: two came, both set up, one still active a month in.
        _user(9301, 1, name="А", set_up=True, settings=everything())
        _user(9302, 15, name="Б", set_up=True, settings=everything())
        _user(9303, 16, name="В", set_up=True, settings=everything(), stopped=True)
        _user(9304, 17, name="Г")
        _days(9302, 15 - 8, cards=2)          # their day 8
        _days(9303, 16 - 3, used=1)           # their day 3: not the second week
        _user(9305, 44, name="Д", set_up=True, settings=everything())
        _user(9306, 45, name="Е", set_up=True, settings=everything(), paused=True)
        _days(9305, 44 - 9, used=1)
        _days(9305, 44 - 30, cards=1)
        _days(9306, 45 - 10, cards=1)
        rows = store.cohorts(bot.COHORT_WEEKS)
        assert len(rows) == bot.COHORT_WEEKS and rows[-1]["last"] == store.day()
        assert rows[-1]["first"] == store.day(-6) and rows[-2]["last"] == store.day(-7)
        now = week(rows, 0)
        assert (now["joined"], now["set_up"], now["now"]) == (1, 1, 1)
        assert now["week2"] is None and now["week5"] is None, "those days have not come"
        two = week(rows, 2)
        assert (two["joined"], two["set_up"], two["now"], two["week2"], two["week5"]) == \
            (3, 2, 1, 1, None), two
        six = week(rows, 6)
        assert (six["joined"], six["set_up"], six["now"], six["week2"], six["week5"]) == \
            (2, 2, 1, 2, 1), six

        sent = []

        async def rich(chat_id, thread_id, blocks):
            sent.append(bot._plain(blocks))

        with patched(bot, "_send_rich", rich):
            asyncio.run(bot.cmd_stats(Msg(user_id=ADMIN), args("когорты")))
        (text,) = sent
        lines = text.split("\n")
        assert lines[0] == "Удержание по неделям прихода"
        assert lines[1] == "Пришли · Всего · Настроили · 2-я нед. · 5-я нед. · Сейчас"
        assert len(lines) == 2 + 3 + 1, "a row a week somebody came in, and the footnote"
        assert lines[2].endswith("· 2 · 2 (100 %) · 2 (100 %) · 1 (50 %) · 1 (50 %)"), lines[2]
        assert lines[3].endswith("· 3 · 2 (67 %) · 1 (33 %) · — · 1 (33 %)"), lines[3]
        assert lines[4].endswith("· 1 · 1 (100 %) · — · — · 1 (100 %)"), lines[4]
    with alone():
        assert "никто не пришёл" in bot._plain(bot.render_cohorts(store.cohorts(4)))


# --- /user ---------------------------------------------------------------------

def test_user_shows_one_user_s_settings_plan_and_numbers():
    with alone():
        _fixture()
        _days(9102, 20, cards=7, cards_order=7, cards_niche_dev=7)

        def ask(ref: str) -> str:
            m = Msg(user_id=ADMIN)
            asyncio.run(bot.cmd_user(m, args(ref)))
            (text,) = m.replies
            return text

        boris = ask("@Boris").split("\n")
        assert ask("9102").split("\n") == boris, "by id or by username, in any case"
        assert boris[:4] == [
            "👤 <b>Борис @boris</b> · <code>9102</code>",
            "✅ получает карточки",
            "План: <b>free</b>",
            (f"С нами с {texts._when(store.user(9102).joined, year=True)} · последний раз "
             f"{texts._when(store.user(9102).active)}"),
        ], boris
        settings = boris.index("<b>Настройки</b>")
        assert boris[settings + 1:settings + 4] == [
            "📝 Только заказы", f"{LABEL['dev']}: все направления",
            "💰 Бюджет любой, в том числе не указанный"]
        assert "<b>Сегодня:</b> 0 карточек · 📨 «Отписал»: 0" in boris
        week = boris.index("<b>За 7 дней:</b> 2 карточки · 📨 «Отписал»: 1 (50%)")
        assert boris[week + 1:week + 3] == ["📝 Заказы 2 (📨 1)", f"{LABEL['dev']} 2"]
        assert "<b>За 30 дней:</b> 9 карточек · 📨 «Отписал»: 1 (11%)" in boris
        assert not any("За всё время" in line for line in boris), "no more than the month said"

        vera = ask("9103")
        assert "⏸ на паузе" in vera and "💼 Только вакансии" in vera
        dina = ask("9105")
        assert "Дина &lt;b&gt;" in dina and "(настройка не закончена)" in dina \
            and "За 7 дней:</b> 0 карточек" in dina
        egor = ask("9106")
        assert "📵 заблокировал(а) бота" in egor
        assert "не нашёл" in ask("@nobody").lower() and "не нашёл" in ask("123").lower()
        assert "/user id" in ask("")


# --- /ban and /unban -------------------------------------------------------------

def test_ban_and_unban_a_user_and_never_an_admin():
    target = 9201
    admin = Phone(ADMIN)
    saved = store.user(ADMIN)
    with nobody(target):
        set_up(target)
        phone = Phone(target)  # its username is u9201
        phone.send("/settings")
        phone.send("/me")
        assert store.user_numbers(target, store.day(), store.day()).get("used") == 1, \
            "a day the bot was used is written once, however often"

        # What is queued for them goes with the ban, counted as skipped.
        order_id = store.insert_order(f"ban fixture {gibberish(9201)}",
                                      dict(ORDER, **MATCHED, source="telegram:-1009201"), ["l"])
        store.outbox_add([target], batch=f"order:{order_id}", order_id=order_id)
        store.outbox_add([target], batch="broadcast:0", priority=store.OUTBOX_BULK,
                         body={"text": "x"})
        skipped = store.delivery_stats(store.day(), store.day()).get("delivery:skipped", 0)

        assert texts.user_usage("ban") in admin.send("/ban")
        assert "Не нашёл" in admin.send("/ban @nosuchname")[0]
        (answer,) = admin.send("/ban @U9201")
        assert answer == texts.banned(store.user(target), 2), answer
        assert "Убрано из очереди: 2" in answer and "/unban 9201" in answer
        assert store.user(target).banned and not store.user(target).gets_cards
        assert not store.conn().execute("SELECT 1 FROM outbox WHERE chat_id = ?",
                                        (target,)).fetchone()
        assert store.delivery_stats(store.day(), store.day())["delivery:skipped"] == skipped + 2
        assert phone.send("/settings") == [texts.BANNED], "turned away"
        assert admin.send("/ban 9201") == [texts.already_banned(store.user(target))]

        (answer,) = admin.send("/unban 9201")
        assert answer == texts.unbanned(store.user(target)) and not store.user(target).banned
        assert phone.send("/pause") == [texts.PAUSED], "and it all works again"
        assert admin.send("/unban u9201") == [texts.not_banned(store.user(target))]

    # An admin is refused, with the reason, and stays unbanned.
    store.join(ADMIN, "Ops")
    try:
        (answer,) = admin.send(f"/ban {ADMIN}")
        assert "админ" in answer and "ADMIN_IDS" in answer, answer
        assert not store.user(ADMIN).banned
    finally:
        if saved is None:
            forget_users(ADMIN)


# --- /plan -------------------------------------------------------------------------

def test_plan_sets_only_a_plan_there_is():
    target = 9301
    admin = Phone(ADMIN)
    with nobody(target):
        set_up(target)
        assert admin.send("/plan") == [texts.PLAN_USAGE]
        (refused,) = admin.send("/plan 9301 gold")
        assert refused == texts.plan_unknown("gold") and "Планы: free." in refused, refused
        assert store.user(target).plan == "free", "and nothing changed"
        assert "Не нашёл" in admin.send("/plan 9302 free")[0]
        assert admin.send("/plan 9301") == [texts.plan_shown(store.user(target))]
        assert "и так план" in admin.send("/plan 9301 free")[0]
        # A second plan, once it exists in users.PLANS, is a line there and
        # nothing else.
        with patched(users, "PLANS", dict(users.PLANS, pro=users.Allows())):
            (answer,) = admin.send("/plan 9301 PRO")
            assert answer.startswith("✅ План") and store.user(target).plan == "pro"
            assert "Планы: free, pro." in admin.send("/plan 9301")[0]
        assert store.user(target).allows == users.allows("free"), \
            "a plan the code no longer knows allows what free does"


# --- who may ---------------------------------------------------------------------

def test_every_owner_command_is_for_admins_only():
    stranger = Phone(9401)
    with nobody(9401):
        for command in OWNER_COMMANDS:
            (answer,) = stranger.send(command)
            assert "только для админов" in answer, (command, answer)
        draft = store.broadcast_draft(ADMIN, "Привет")
        assert stranger.press(f"bc:{draft}:1") == texts.BROADCAST_ADMINS
        assert store.broadcast(draft)["state"] == "draft", "a stranger's tap sends nothing"
        store.broadcast_cancel(draft)

    names = [name for name, _ in bot.ADMIN_COMMANDS]
    for command in OWNER_COMMANDS:
        name = command.split()[0][1:]
        assert name in names, f"/{name} is in the admins' menu"
        assert f"/{name} " in bot.help_text(admin=True)
        assert f"/{name} " not in bot.help_text(admin=False), "and not in a user's /help"
    assert all(name not in names for name, _ in bot.PUBLIC_COMMANDS)


# --- /broadcast -------------------------------------------------------------------

def _readers(first: int, n: int, set_up_too: int) -> list[int]:
    """`n` users from `first`, the first `set_up_too` of them set up for
    every card, the rest not set up: written in one go."""
    ids = list(range(first, first + n))
    store.conn().executemany(
        "INSERT INTO users (user_id, name, joined, active, settings, set_up, plan)"
        " VALUES (?,?,?,?,?,?,'free')",
        [(i, f"Reader {i}", store.now(), store.now(), everything().to_json(),
          int(k < set_up_too)) for k, i in enumerate(ids)])
    store.conn().commit()
    return ids


def test_a_broadcast_to_a_thousand_users_keeps_the_limits_and_lets_cards_through():
    """A preview first, nothing sent before «Отправить»; then every user who
    takes messages gets it once — paused and not set up included — at
    Telegram's pace, while an order's cards that come in meanwhile go
    before the rest of it; one who stopped, was banned or blocked the bot
    since is skipped when their turn comes; and the report counts it all."""
    clock = FakeClock()
    admin = Phone(ADMIN)
    with alone():
        readers = _readers(950_000, 1000, set_up_too=300)
        # Not in the audience at all.
        for user_id, flag, on in ((960_001, "stopped", True), (960_002, "banned", True),
                                  (960_003, "reachable", False)):
            _readers(user_id, 1, 1)
            store.set_flag(user_id, flag, on)
        store.set_flag(readers[5], "paused", True)

        text = "/broadcast Привет! Новая ниша — видео"
        bold = MessageEntity(type="bold", offset=text.index("Новая"), length=len("Новая ниша"))
        (preview,) = admin.send(text, entities=[bold])
        assert "на паузе" in preview and "не закончил настройку" in preview, \
            "the preview says whom «all» takes in"
        assert "Получат 1000" in preview and preview.endswith(
            "Привет! <b>Новая ниша</b> — видео"), preview
        assert admin.labels() == [texts.BROADCAST_SEND, texts.BROADCAST_CANCEL]
        assert store.outbox_depth()["bulk"] == 0, "nothing goes before «Отправить»"
        (draft,) = store.conn().execute("SELECT id FROM broadcasts").fetchall()
        broadcast_id = draft["id"]

        preview_id = admin.last
        admin.tap(texts.BROADCAST_SEND, preview_id)
        assert admin.sent[-1] == texts.broadcast_queued(broadcast_id, 1000)
        assert store.outbox_depth()["bulk"] == 1000
        assert admin.tap(texts.BROADCAST_SEND, preview_id) == \
            texts.broadcast_state(broadcast_id, "sending"), \
            "a second tap sends nothing twice"
        assert store.outbox_depth()["bulk"] == 1000

        # Gone since the tap: their rows are skipped when their turn comes.
        late = readers[-3:]
        store.ban(late[0])
        store.set_flag(late[1], "stopped", True)
        store.set_flag(late[2], "reachable", False)
        blocked, refused = readers[100:105], readers[400:403]

        order_id = store.insert_order(f"broadcast order {gibberish(950)}",
                                      dict(ORDER, **MATCHED, title="Заказ во время рассылки",
                                           source="telegram:-1009500"), ["l"])
        payload = json.loads(store.get_order(order_id)["payload"])
        sent: list[tuple[float, int, str]] = []
        dealt = []
        reports = []

        async def telegram(chat_id, text, markup):
            if chat_id in blocked:
                raise TelegramForbiddenError(METHOD, "Forbidden: bot was blocked by the user")
            if chat_id in refused and "Новая ниша" in text:
                raise TelegramBadRequest(METHOD, "Bad Request: message is too long")
            sent.append((clock.now(), chat_id, text))
            if len(sent) == 200:
                dealt.append(clock.now())
                await bot.deliver(order_id, payload, ["l"])
            return len(sent)

        async def report(chat_id, thread_id, text, markup=None):
            reports.append((chat_id, text))

        with patched(cfg, "dry_run", False), patched(bot, "_send", report):
            flush(telegram, clock=clock)

        news = [(at, chat) for at, chat, text in sent if "Новая ниша" in text]
        cards = [(at, chat) for at, chat, text in sent if "Заказ во время рассылки" in text]
        assert sorted(chat for _, chat in news) == sorted(
            set(readers) - set(blocked) - set(refused) - set(late)), "every one once"
        assert readers[5] in {chat for _, chat in news} and \
            readers[999 - 3] in {chat for _, chat in news}, \
            "paused and not set up are told too"
        card_readers = set(readers[:300]) - {readers[5]} - set(blocked)
        assert sorted(chat for _, chat in cards) == sorted(card_readers)

        moments = [at for at, _, _ in sent]
        assert all(later - earlier >= 1.0
                   for earlier, later in zip(moments, moments[25:], strict=False)), \
            "never more than 25 in any second"
        by_chat = defaultdict(list)
        for at, chat, _ in sent:
            by_chat[chat].append(at)
        assert all(b - a >= outbox.PER_CHAT for times in by_chat.values()
                   for a, b in pairwise(times)), "never two in one chat within a second"
        assert cards[0][0] - dealt[0] < 1.0, "the order's cards start at once"
        assert cards[-1][0] - dealt[0] < len(cards) / 25 + 2, \
            "and are not held back behind the broadcast's other 800"
        assert news[-1][0] > cards[-1][0], "which goes on after them"

        row = store.broadcast(broadcast_id)
        assert (row["state"], row["queued"], row["sent"], row["lost"], row["skipped"]) == \
            ("done", 1000, 989, 3, 8), dict(row)
        assert reports == [(ADMIN, texts.broadcast_report(row))], "reported once, to its author"
        assert reports[0][1].split("\n")[1:] == [
            "✅ Доставлено: 989 из 1000",
            "⚠️ Не доставлено: 3 — Telegram не принял, подробности в /logs outbox",
            "Пропущено: 8 — с начала рассылки остановили бота, забанены или заблокировали его",
        ]
        assert all(not store.user(chat).reachable for chat in blocked)
        assert store.outbox_waiting() == 0


def test_a_broadcast_s_report_survives_a_network_blip_and_so_does_the_outbox():
    """The report is all its author hears of a broadcast. One that drained
    before a restart is reported at the start, and one that drains as the
    outbox runs when its last row settles; the network failing as either
    report goes neither loses it — the broadcast is done only once its report
    went, and it is tried again — nor stops the outbox."""
    reports, tries = [], []

    async def report(chat_id, thread_id, text, markup=None):
        tries.append(chat_id)
        if len(tries) in (1, 3):
            raise TelegramNetworkError(METHOD, "Connection reset by peer")
        reports.append((chat_id, text))

    async def telegram(chat_id, text, markup):
        return 1

    async def run(seconds: float) -> None:
        try:
            await asyncio.wait_for(bot.outbox_loop(), seconds)
        except TimeoutError:
            pass

    with alone():
        _readers(953_000, 2, 2)
        before = store.broadcast_draft(ADMIN, "До перезапуска")
        assert store.broadcast_send(before, [953_000]) == 1
        store.outbox_done(store.conn().execute("SELECT id FROM outbox").fetchone()["id"])
        with patched(cfg, "dry_run", False), patched(bot, "_send", report), \
                patched(bot, "_post", telegram), patched(bot, "REPORT_AGAIN", 0.05), \
                patched(bot, "_report_wait", 0.0), patched(bot, "sender", None):
            asyncio.run(run(0.5))
            assert store.broadcast(before)["state"] == "done" and len(reports) == 1, \
                "the report that failed at the start went on the next try, and the loop lived"
            during = store.broadcast_draft(ADMIN, "Во время работы")
            assert store.broadcast_send(during, [953_000, 953_001]) == 2
            asyncio.run(run(1.0))
        assert store.outbox_waiting() == 0, "the outbox went on"
        assert store.broadcast(during)["state"] == "done" and len(reports) == 2 and \
            len(tries) == 4, "the second report failed too, once, and went after all"
        assert [text.split("\n")[1] for _, text in reports] == \
            ["✅ Доставлено: 1 из 1", "✅ Доставлено: 2 из 2"]


def test_a_broadcast_can_be_cancelled_and_dry_run_sends_nothing():
    admin = Phone(ADMIN)
    with alone():
        _readers(951_000, 3, 3)
        assert admin.send("/broadcast") == [texts.BROADCAST_USAGE]
        assert "Слишком длинно" in admin.send("/broadcast " + "а" * 4000)[0]

        admin.send("/broadcast Отменим")
        preview = admin.last
        admin.tap(texts.BROADCAST_CANCEL, preview)
        assert admin.sent[-1] == texts.BROADCAST_CANCELLED
        assert "отменена" in admin.tap(texts.BROADCAST_SEND, preview), "a cancelled one stays so"
        assert store.outbox_waiting() == 0

        with patched(cfg, "dry_run", True):
            admin.send("/broadcast Всухую")
            admin.tap(texts.BROADCAST_SEND)
        assert admin.sent[-1] == texts.BROADCAST_DRY and store.outbox_waiting() == 0
        assert "Этой рассылки уже нет" in admin.press("bc:99999:1")

        # Nobody to tell: done at once, and said so.
        for user_id in range(951_000, 951_003):
            store.set_flag(user_id, "stopped", True)
        admin.send("/broadcast Некому")
        assert "Получат 0" in admin.sent[-1]
        admin.tap(texts.BROADCAST_SEND)
        assert admin.sent[-1] == texts.BROADCAST_NOBODY


def test_status_shows_the_users_and_a_broadcast_going_out():
    with alone():
        _fixture()
        broadcast_id = store.broadcast_draft(ADMIN, "Новости")
        assert store.broadcast_send(broadcast_id, [9101, 9102]) == 2
        store.outbox_done(store.conn().execute(
            "SELECT id FROM outbox WHERE chat_id = 9101").fetchone()["id"])
        text = "\n".join(bot.status_lines())
        assert "👥 Пользователей: 7 · 📤 Получают карточки: 2" in text, text
        assert "(карточек 0, рассылки 1)" in text
        assert f"📣 Рассылка #{broadcast_id}: доставлено 1 из 2" in text


# --- the recap ---------------------------------------------------------------------

def test_the_recap_goes_to_the_admins_and_to_no_user():
    sent = []

    async def rich(chat_id, thread_id, blocks):
        sent.append((chat_id, bot._plain(blocks)))

    mornings: list[int] = []

    async def morning():
        """The recap's hour comes once; the second time the bot stops."""
        mornings.append(1)
        if len(mornings) > 1:
            raise asyncio.CancelledError

    with alone(), patched(bot, "_send_rich", rich), patched(bot, "_sleep_until_recap", morning), \
            patched(cfg, "dry_run", False):
        _fixture()
        _readers(952_000, 5, 5)
        try:
            asyncio.run(bot.recap_loop())
        except asyncio.CancelledError:
            pass
    assert sent, "the recap went"
    assert {chat for chat, _ in sent} == bot.ADMINS, "to the admins, and to no user"
    assert sent[0][1].startswith(f"Пользователи · Итоги за {bot._day(store.day(-1))}"), \
        "the users and their cards first"
    assert "Пользователи: всего 12 · новых 0 · активных 2 · получали карточки 1" in sent[0][1], \
        "yesterday's: Борис used the bot, Егор got a card"
    assert "За период: ⏸ поставили на паузу 0 · ⏹ остановили бота 0" in sent[0][1], \
        "and who left and came back"
