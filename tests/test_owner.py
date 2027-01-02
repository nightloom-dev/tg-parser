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
from datetime import datetime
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
    READER_PLAN,
    FakeClock,
    Msg,
    Phone,
    args,
    balanced,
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
OWNER_COMMANDS = ("/users", "/user 1", "/ban 1", "/unban 1", "/forget 1", "/plan 1 free",
                  "/invoice 1", "/broadcast Привет")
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
    db.execute("INSERT INTO users (user_id, name, username, joined, active, plan)"
               " VALUES (?,?,?,?,?,'free')", (user_id, name, username, at, at))
    for flag, on in flags.items():
        db.execute(f"UPDATE users SET {flag} = ? WHERE user_id = ?", (int(on), user_id))
    db.commit()
    if settings is not None:
        store.save_settings(user_id, settings)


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
        "За 7 дней: карточка пришла 3 · сами заходили 2 (писали или нажимали кнопку)",
        "🟢 Лента включена: 2",
        "⏸ на паузе 1 · ⏹ остановили 1 · 📵 заблокировали бота 1 · 🚫 забанены 1",
    ], lines
    # Анна and Борис get cards: both chose orders, Анна vacancies too; both
    # development, Анна every niche.
    spread = lines.index("<b>Что выбрали</b> те, у кого лента включена:")
    assert lines[spread + 1:spread + 5] == [
        "📝 Заказы 2 · 💼 Вакансии 1",
        f"{LABEL['dev']} 2 · {LABEL['design']} 1 · {LABEL['video']} 1 · {LABEL['three_d']} 1"
        f" · {LABEL['crypto']} 1",
        "💰 Бюджет: любой 2",
        "💵 Зарплата: любая 1",
    ], lines
    assert lines[-1] == "Ещё: /users все · /users тихие · /users топ" and "/user_…" in lines[-2]
    latest = lines.index("<b>Последние 7</b>")
    assert [line.split(" · ")[1] for line in lines[latest + 1:latest + 8]] == [
        f"/user_{i}" for i in (9105, 9101, 9102, 9106, 9103, 9104, 9107)
    ], "newest first, each with the command that opens them: a tap, not an id to retype"
    assert lines[latest + 1].startswith("• Дина &lt;b&gt; · ") and \
        lines[latest + 1].endswith("⏳ лента не настроена"), "a name is escaped"
    assert lines[latest + 2].startswith("• Анна @anna · ") and \
        lines[latest + 2].endswith("🟢 лента включена"), \
        "the words the user's own menu says it in: a feed that is on may have brought nothing"
    assert lines[latest + 4].endswith("📵 бот заблокирован")
    assert lines[latest + 5].endswith("⏸ на паузе") and lines[latest + 7].endswith("🚫 в бане")
    assert "(а)" not in text and len(text) < 4096

    # The command in a line opens that user, as /user with the id does.
    with alone():
        _fixture()
        typed, tapped = Phone(ADMIN).send("/user 9102"), Phone(ADMIN).send("/user_9102")
        assert typed == tapped and "Борис @boris" in tapped[0]
        assert Phone(9102).send("/user_9101") != tapped, "and is an admin's, like /user"

        # /users все: every user, newest first, a line each as /users writes its newest.
        (every,) = Phone(ADMIN).send("/users все")
        rows = [line for line in every.split("\n") if line.startswith("• ")]
        assert every.startswith(f"👥 <b>Все пользователи - {len(rows)}</b>"), every
        assert [r.split(" · ")[1] for r in rows if r.split(" · ")[1].startswith("/user_910")] == [
            f"/user_{i}" for i in (9105, 9101, 9102, 9106, 9103, 9104, 9107)]
        # Past one message, every line still comes, over as many as it takes.
        many = [users.User(id=10_000 + i, name="Очень длинное имя пользователя " * 2,
                           joined=store.now()) for i in range(200)]
        with patched(store, "latest_users", lambda limit: many):
            pages = Phone(ADMIN).send("/users все")
        assert len(pages) > 1 and all(len(p) <= 4096 for p in pages)
        assert sum(p.count("\n• ") + p.startswith("• ") for p in pages) == 200


# The fixture's users as they are now, whatever the period.
NOW = ("Сейчас: лента включена у 2 · ⏸ на паузе 1 · ⏹ остановили 1 · 📵 заблокировали бота 1"
       " · 🚫 забанены 1")
# Under the product block: what its words mean, and where the rest is.
FOOT = ("«Сами заходили» - писали боту или нажимали кнопку. Доля - отметки «Отписал» за эти дни"
        " к карточкам за эти же дни, от 20 карточек. По нишам сумма может быть больше итога: карточка идёт"
        " в каждую нишу получателя.")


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
        "Пользователи: всего 7 · новых 4",
        NOW,
        # Three people were sent a card, two came to the bot themselves, one
        # pressed «Отписал»: people, where the line under it counts acts.
        "За период: карточка пришла 3 · сами заходили 2 · отмечали «Отписал» 1",
        "Уходы и возвраты, раз: ⏸ пауза 2 · ⏹ стоп 1 · 📵 блок бота 1 · ▶️ вернули ленту 1",
        # Four came, three have set up, and the one who has not saw /start
        # and no further: the step /user names for them.
        "Настройка новых: закончили 3 из 4 · остановились на шаге: /start 1",
        "Карточки · Доставлено · Отписал · Доля",
        # No share of six cards: one tap would be seventeen points of it.
        "Всего · 6 · 1 · -",
        "📝 Заказы · 4 · 1 · -",
        "💼 Вакансии · 2 · 0 · -",
        f"{LABEL['dev']} · 4 · 1 · -",
        f"{LABEL['design']} · 1 · 0 · -",
        f"{LABEL['video']} · 1 · 0 · -",
        # Анна got 3, Борис 2, Егор 1: three people are listed, not averaged.
        # Nobody's feed was on all week and empty.
        ("Карточек у каждого из получавших (3 чел.): 1 · 2 · 3 · от 50 в день: 0 · "
         "без карточек 7 дн.: 0"),
        "Скорость · Карточек · ≤5 мин · ≤1 ч · ≤6 ч",
        "Все · 6 · 2 · 5 · 5",
        "💬 Telegram · 4 · 2 · 3 · 3",
        "👽 Reddit · 2 · 0 · 2 · 2",
        "Команды: /start 4 · /me 2",
        "⚠️ Не доставлено: карточек 1 · других сообщений 1",
        ("Пропущено: 3 - получатель с тех пор на паузе, остановил бота, забанен или "
         "заблокировал его"),
        (f"{FOOT} Скорость - от публикации поста до карточки, без первых карточек после"
         " настройки. Удержание по неделям - /stats когорты."),
    ], week
    # Today alone: Анна and Дина came, Анна got three cards and used the bot.
    assert today.split("\n")[1:9] == [
        "Пользователи: всего 7 · новых 2",
        NOW,
        "За период: карточка пришла 1 · сами заходили 1 · отмечали «Отписал» 0",
        "Уходы и возвраты, раз: ⏸ пауза 0 · ⏹ стоп 0 · 📵 блок бота 0 · ▶️ вернули ленту 1",
        "Настройка новых: закончили 1 из 2 · остановились на шаге: /start 1",
        "Карточки · Доставлено · Отписал · Доля",
        "Всего · 3 · 0 · -",
        "📝 Заказы · 2 · 0 · -",
    ], today
    assert ("Карточек у каждого из получавших (1 чел.): 3 · от 50 в день: 0 · "
            "без карточек 7 дн.: 0") in today
    assert "Не доставлено" not in today and "Пропущено" not in today
    assert "Скорость ·" not in today and "Команды" not in today, "nothing counted, nothing said"
    assert sent[1].startswith("Статистика за сегодня"), "the totals come after it, as before"

    # A share is said of enough to take one of — MIN_BASE — and never of more
    # marks than cards: a mark counts on the day of the tap, a card on its own.
    assert bot.MIN_BASE == 20 and bot._share(5, 19) == bot.NO_SHARE == "-"
    assert bot._share(5, 20) == "25%" and bot._share(21, 20) == "-"
    assert bot._of(3, 5) == "3" and bot._of(12, 20) == "12 (60%)"
    # Five or more who got cards: the median and the most, not a list.
    many = dict(product_of(week), spread=[1, 2, 3, 4, 40])
    assert "Карточек на получавшего (5 чел.): медиана 3, максимум 40" in \
        bot._plain(bot.render_product("Итоги", many))


def product_of(report: str) -> dict:
    """A product block's numbers with nothing in them but the users', for a
    check that draws one line of it."""
    users_ = dict.fromkeys(("total", "new", "new_set_up", "active", "got_cards", "gets_cards",
                            "set_up", "used", "marked", *(k for k, _ in texts.USER_STATES)), 0)
    return {"users": users_, "cards": {"cards": 50}, "delivery": {}, "undelivered": 0}


def test_a_period_with_no_cards_says_so():
    text = bot._plain(bot.render_product("Итоги", dict(product_of(""), cards={})))
    assert "Карточек за период не было." in text and "Доставлено" not in text
    assert "новых 0" in text and "настроили" not in text
    assert "Настройка новых" not in text and "Карточек" not in text.replace(
        "Карточек за период не было.", "")


def test_the_setup_funnel_counts_how_far_each_new_user_got():
    """Every setup screen a new user sees is the furthest step they reached;
    the funnel counts the period's new users at each, and one who has set up
    counts as through them all, whenever they did. The filters are no steps:
    opened from the summary, they move nobody on."""
    def steps() -> list[int]:
        return store.setup_funnel(store.day(), store.day())

    with alone(), nobody(9201, 9202, 9203, 9204):
        assert users.STEPS == ("start", "sections", "niches", "subs", "summary", "done")
        assert steps() == [0] * len(users.STEPS)
        assert len(texts.SETUP_STEPS) == len(users.STEPS) and users.DONE_STEP == 5
        assert set(account.STEP_OF.values()) == set(range(len(users.STEPS)))

        only_start = Phone(9201)
        only_start.send("/start")
        assert steps() == [1, 0, 0, 0, 0, 0]

        niches = Phone(9202)
        niches.send("/start")
        niches.tap(texts.START)
        niches.tap("📝 Заказы")
        niches.tap(texts.NEXT)
        assert store.user(9202).reached == 2 and steps() == [2, 1, 1, 0, 0, 0]
        niches.tap(texts.BACK)
        assert store.user(9202).reached == 2, "going back takes nothing back"

        done = Phone(9203)
        done.send("/start")
        done.tap(texts.START)
        done.tap("💼 Вакансии")
        done.tap(texts.NEXT)
        done.tap("🎨 Дизайн")
        for at in (3, 4):   # the sub-niches, the summary
            done.tap(texts.NEXT)
            assert store.user(9203).reached == at
        done.tap(texts.PARTS["sal"])
        done.tap(texts.PART_TO_SUMMARY)
        assert store.user(9203).reached == 4, "a filter is no step of the setup"
        done.tap(texts.DONE)
        assert store.user(9203).reached == users.DONE_STEP
        assert steps() == [3, 2, 2, 1, 1, 1]
        # A part of the settings opened after setup is no step of it.
        done.send("/settings")
        done.tap(texts.PARTS["sec"])
        assert store.user(9203).reached == users.DONE_STEP

        # Set up before the steps were kept: through every one of them.
        _user(9204, 0, name="Давний", settings=everything(), set_up=True)
        assert store.user(9204).reached == 0 and steps() == [4, 3, 3, 2, 2, 2]
        # Of those who came, how many finished — and for the rest the step
        # each stopped at, which is the one /user names for that person.
        assert bot._funnel(steps()) == \
            "закончили 2 из 4 · остановились на шаге: /start 1 · ниши 1", bot._funnel(steps())
        assert bot._funnel([5, 5, 5, 5, 5, 5]) == "закончили 5 из 5"
        assert bot._funnel([40, 35, 30, 30, 27, 22]) == \
            "закончили 22 из 40 (55%) · остановились на шаге: /start 5 · разделы 5 · " \
            "направления 3 · сводка 5", "a share from MIN_BASE on, and the stops add up"

        # /user says where someone who has not finished stopped, in the words
        # of that line and with no verdict: they may be on the screen now.
        m = Msg(user_id=ADMIN)
        asyncio.run(bot.cmd_user(m, args("9202")))
        assert "Настройка не закончена: последний шаг - «ниши»" in m.replies[0]
        assert "бросил" not in m.replies[0]
        for user_id in (9201, 9203):
            m = Msg(user_id=ADMIN)
            asyncio.run(bot.cmd_user(m, args(str(user_id))))
            assert "последний шаг" not in m.replies[0], user_id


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
                                      exclude_formats=["office", "hybrid"],
                                      exclude_places=["reddit", "hn"]))
        _days(9108, 20, cards=4, cards_order=4)
        assert [u.id for u in store.quiet_users(week, today)] == [9108], \
            "on all week and empty; the newcomer has not had a week yet"
        assert [u.id for u in store.quiet_users(store.day(-1), today)] == [9108, 9102, 9109], \
            "over two days: Борис's cards were before them, and Игорь was here by then"
        quiet = ask("тихие").split("\n")
        assert quiet[0] == "🔇 <b>Без карточек 7 дней - 1</b>"
        assert "лента сейчас включена" in quiet[1] and "паузу" in quiet[1], \
            "who they are, and the one way the list can be wrong"
        assert quiet[3].startswith("• Зоя @zoya · /user_9108 · с ")

        assert store.card_spread(week, today) == [1, 2, 3]
        assert store.flooded(week, today, 3) == 1 and store.flooded(week, today, 4) == 0
        assert [(u.id, cards, marks) for u, cards, marks in store.top_users(week, today, 10)] == [
            (9102, 2, 1), (9101, 3, 0), (9106, 1, 0)]
        top = ask("топ").split("\n")
        assert top[0] == "🏆 <b>Отклики и карточки за 7 дней</b>"
        assert top[2:] == ["1. Борис @boris · /user_9102 · 📨 1 · 2 карточки",
                           "2. Анна @anna · /user_9101 · 📨 0 · 3 карточки",
                           "3. Егор · /user_9106 · 📨 0 · 1 карточка"]
        store.conn().execute("DELETE FROM user_days WHERE kind LIKE 'pitched%'")
        store.conn().commit()
        assert "Никто не отмечал «Отписал» - по числу карточек:" in ask("топ"), \
            "a list by cards alone says it is one"
        assert ask("что-то") == texts.USERS_USAGE

        # And how the four who get cards set their filters.
        lines = ask("").split("\n")
        at = lines.index("💰 Бюджет: любой 2 · от $1 000 1 · скрывают «без бюджета» 1")
        assert lines[at + 1:at + 5] == [
            "💵 Зарплата: любая 1 · от $2 000 1 · скрывают «без зарплаты» 1",
            "🏠 Не берут формат: офис 1 · гибрид 1",
            "🚫 Исключили: Россия 1",
            "📡 Исключили источники: Reddit 1 · Hacker News 1"], lines
        # The product block of the week says the quiet one, and where to look.
        product = bot._plain(bot.render_product("Итоги", bot.product_numbers(week, today, {})))
        assert "без карточек 7 дн.: 1" in product and "/users тихие" in product
        day = bot._plain(bot.render_product("Итоги", bot.product_numbers(today, today, {})))
        assert "без карточек 7 дн.: 1" in day, \
            "a day's report still looks a week back for a quiet feed"
        month = bot._plain(bot.render_product(
            "Итоги", bot.product_numbers(store.day(-29), today, {})))
        assert "без карточек 7 дн.: 1" in month, \
            "and so does a month's: the count is of the people /users тихие lists"
        assert bot._quiet_days(today) == (week, today)


def test_cohorts_follow_each_week_s_users_into_the_weeks_after():
    """The users by the calendar week they came in, so a user stays in their
    row from one reading to the next; who came back is who wrote or tapped —
    a card arriving is no return."""
    weekday = datetime.strptime(store.day(), "%Y-%m-%d").weekday()

    def ago(weeks_back: int, on: int) -> int:
        """How many days ago the `on`-th day (0: Monday) of that week was."""
        return weekday + 7 * weeks_back - on

    def week(rows: list[dict], back: int) -> dict:
        return rows[len(rows) - 1 - back]

    with alone():
        # This week: one came and set up. Three weeks ago: three came, two set
        # up; one came back on their days 8–14, one stopped since. Seven
        # weeks ago: two came, both set up and back a week in, one a month in.
        _user(9301, ago(0, 0), name="А", set_up=True, settings=everything())
        _user(9302, ago(3, 0), name="Б", set_up=True, settings=everything())
        _user(9303, ago(3, 1), name="В", set_up=True, settings=everything(), stopped=True)
        _user(9304, ago(3, 2), name="Г")
        _days(9302, ago(3, 0) - 8, used=1)       # their day 9: the second week
        _days(9303, ago(3, 1) - 3, used=1)       # their day 4: not the second week
        _days(9303, ago(3, 1) - 9, cards=2)      # a card that week: sent, not come back
        _user(9305, ago(7, 0), name="Д", set_up=True, settings=everything())
        _user(9306, ago(7, 1), name="Е", set_up=True, settings=everything(), paused=True)
        _days(9305, ago(7, 0) - 9, used=1)
        _days(9305, ago(7, 0) - 30, used=1)
        _days(9306, ago(7, 1) - 10, used=1)
        _days(9306, ago(7, 1) - 30, cards=1)
        rows = store.cohorts(bot.COHORT_WEEKS)
        assert len(rows) == bot.COHORT_WEEKS
        assert (rows[-1]["first"], rows[-1]["last"]) == (store.day(-weekday),
                                                         store.day(6 - weekday)), \
            "Monday to Sunday, the newest the week going on"
        assert rows[-1]["open"] and not rows[-2]["open"]
        assert rows[-2]["last"] == store.day(-weekday - 1)
        now = week(rows, 0)
        assert (now["joined"], now["set_up"], now["now"]) == (1, 1, 1)
        assert now["week2"] is None and now["week5"] is None, "those days have not come"
        three = week(rows, 3)
        assert (three["joined"], three["set_up"], three["now"], three["week2"],
                three["week5"]) == (3, 2, 1, 1, None), three
        seven = week(rows, 7)
        assert (seven["joined"], seven["set_up"], seven["now"], seven["week2"],
                seven["week5"]) == (2, 2, 1, 2, 1), seven

        sent = []

        async def rich(chat_id, thread_id, blocks):
            sent.append(bot._plain(blocks))

        with patched(bot, "_send_rich", rich):
            asyncio.run(bot.cmd_stats(Msg(user_id=ADMIN), args("когорты")))
        (text,) = sent
        lines = text.split("\n")
        assert lines[0] == "Удержание по неделям прихода"
        assert lines[1] == ("Неделя · Пришло · Настроили · Заходили, 2-я нед. · "
                            "Заходили, 5-я нед. · Лента вкл.")
        assert len(lines) == 2 + 3 + 1, "a row a week somebody came in, and the footnote"
        # Counts, with no share of two or three people.
        assert lines[2].endswith("· 2 · 2 · 2 · 1 · 1"), lines[2]
        assert lines[3].endswith("· 3 · 2 · 1 · - · 1"), lines[3]
        assert lines[4].endswith("(идёт) · 1 · 1 · - · - · 1"), lines[4]
        assert "с понедельника по воскресенье" in lines[5] and "от 20 человек" in lines[5]
        big = [dict(week(rows, 7), joined=40, set_up=30, week2=20, week5=10, now=8)]
        assert bot._plain(bot.render_cohorts(big)).split("\n")[2].endswith(
            "· 40 · 30 (75%) · 20 (50%) · 10 (25%) · 8 (20%)"), "a share of enough people"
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
            "🟢 лента включена",
            "План: <b>free</b>",
            (f"С нами с {texts._when(store.user(9102).joined, year=True)} · последний раз "
             f"{texts._when(store.user(9102).active)}"),
        ], boris
        settings = boris.index("<b>Настройки</b>")
        assert boris[settings + 1:settings + 4] == [
            "📝 Только заказы", f"{LABEL['dev']}: все направления",
            "💰 Бюджет любой, в том числе не указанный"]
        came = boris.index("<b>Карточек пришло</b>")
        assert boris[came + 1:came + 4] == [
            "Сегодня: <b>0</b>", "За 7 дней: <b>2</b> · 📨 Отклики: 1",
            "За 30 дней: <b>9</b> · 📨 Отклики: 1"], "what /me shows them, a line a range"
        assert not any("За всё время" in line for line in boris), "no more than the month said"
        week = boris.index("<b>Что пришло за 7 дней</b>")
        assert boris[week + 1:week + 3] == ["📝 Заказы 2 (📨 1)", f"Ниши: {LABEL['dev']} 2"]
        # Why nothing comes, when no filter is to blame: how the last days'
        # posts stand against their settings as they are now.
        assert boris[-1].startswith("Посты за 7 дней против нынешних настроек: подошло бы ") and \
            "не их раздел или ниша" in boris[-1] and "отсеяли фильтры" in boris[-1]

        vera = ask("9103")
        assert "⏸ на паузе" in vera and "💼 Только вакансии" in vera
        dina = ask("9105")
        assert "Дина &lt;b&gt;" in dina and "⏳ лента не настроена" in dina and \
            "не закончена" not in dina, "said once, by the state"
        assert "Карточек пришло" not in dina and "Посты за" not in dina, \
            "no feed yet: nothing came, and nothing was kept from it"
        egor = ask("9106")
        assert "📵 бот заблокирован" in egor
        assert "не нашёл" in ask("@nobody").lower() and "не нашёл" in ask("123").lower()
        assert "/user id" in ask("")


def test_user_with_every_profile_full_still_arrives():
    """Pro allows five profiles and /user prints each one in full, with the
    Team groups and the numbers under them: past Telegram's 4096 characters
    the one message was refused, and the admin got nothing. It comes in
    parts now, each whole HTML, and nothing is left out."""
    from src.tgparser.core import facts

    full = users.Settings(
        sections=list(facts.SECTIONS),
        niches={n.key: [sub.key for sub in n.subs] for n in catalog.CATALOG},
        min_budget_usd=users.BUDGETS[-1], min_salary_usd=users.SALARIES[-1],
        exclude_formats=["office"], exclude_countries=[m.country for m in users.MARKETS],
        exclude_currencies=[m.currency for m in users.MARKETS if m.currency])
    with alone():
        # A name as long as Telegram's two halves of 64 allow.
        _user(9301, 3, name="Полина " + "Ж" * 120, username="polina", settings=full,
              set_up=True)
        store.conn().execute("UPDATE users SET plan = 'pro' WHERE user_id = 9301")
        store.conn().commit()
        for _ in range(4):
            assert store.add_profile(9301, full, 5) is not None
        # A week of cards from every niche and every place, some written to.
        kinds = ["cards", "pitched", *(f"{k}:{s}" for s in facts.SECTIONS
                                       for k in ("cards", "pitched")),
                 *(f"{k}:niche:{n.key}" for n in catalog.CATALOG for k in ("cards", "pitched")),
                 *(f"cards:src:{place}" for place in texts.PLACES)]
        store.conn().executemany("INSERT INTO user_days (user_id, day, kind, n) VALUES (?,?,?,?)",
                                 [(9301, store.day(-1), kind, 99) for kind in kinds])
        store.conn().commit()
        m = Msg(user_id=ADMIN)
        asyncio.run(bot.cmd_user(m, args("9301")))
        assert len(m.replies) > 1, [len(r) for r in m.replies]
        assert all(len(r) <= 4096 and balanced(r) for r in m.replies), [len(r) for r in m.replies]
        whole = "\n".join(m.replies)
        assert m.replies[0].startswith("👤 <b>Полина ЖЖЖ")
        assert all(f"\n{i}. " in whole for i in range(1, 6)), "every profile"
        assert "<b>Карточек пришло</b>" in whole and "Посты за 7 дней" in whole, \
            "and the numbers after them"


def test_user_lists_the_invoices_and_where_the_plan_came_from():
    """Every notice about money tells the payer to name the invoice's number
    to support (R14-002): /user lists a person's last invoices — number, plan
    and term, sum, status and when — and says whether the plan running is the
    trial, paid for, or given by /plan, which one line used to say alike."""
    target = 9601
    admin = Phone(ADMIN)

    def plan_line() -> str:
        (text,) = admin.send(f"/user {target}")
        return next(line for line in text.split("\n") if line.startswith("План:"))

    with nobody(target):
        store.join(target, "Анна")
        store.save_settings(target, everything())
        assert store.finish_setup(target, users.TRIAL_PLAN, users.TRIAL_DAYS)
        assert "пробный" in plan_line(), plan_line()
        (text,) = admin.send(f"/user {target}")
        assert "Счета" not in text, "no invoices, no block of them"

        gone = store.payment_open(target, "plus", 1, 10)
        store.payment_invoice(gone, "uuid-gone", "https://pay.example/gone")
        store.payment_close(gone, "expired", "cancel")
        paid = store.payment_open(target, "pro", 12, 200)
        store.payment_invoice(paid, "uuid-paid", "https://pay.example/paid")
        assert store.pay(paid, lambda u: {"text": "оплачено"}, "paid_over") is not None
        waiting = store.payment_open(target, "plus", 3, 25)
        line = plan_line()
        assert "оплачен" in line and f"#{paid}" in line, line
        (text,) = admin.send(f"/user {target}")
        lines = text.split("\n")
        head = lines.index("<b>Счета</b>")
        assert [line.split(" ")[1] for line in lines[head + 1:head + 4]] == [
            f"#{waiting}", f"#{paid}", f"#{gone}"], "the newest first"
        for number, said in ((waiting, ("Plus на 3 месяца", "$25", "открыт")),
                             (paid, ("Pro на 12 месяцев", "$200", "оплачен")),
                             (gone, ("Plus на 1 месяц", "$10", "истёк", "cancel"))):
            (row,) = [line for line in lines if line.startswith(f"• #{number} ")]
            assert all(part in row for part in said), (said, row)
            assert texts._when(store.payment(number)["at"], year=True) in row, row
        assert "/invoice" in text, "and how to see one whole"

        admin.send(f"/plan {target} pro 30")
        assert "выдан через /plan" in plan_line(), plan_line()
        admin.send(f"/plan {target} plus")
        assert "без срока" in plan_line() and "/plan" in plan_line(), plan_line()
        admin.send(f"/plan {target} free")
        assert plan_line() == "План: <b>free</b>", "the default plan came from nowhere"


def test_invoice_finds_one_by_the_number_its_payer_names():
    """«I paid, №17, nothing happened»: /invoice 17 (or #17, №17) shows the
    invoice whole — who, for what, the sum, the status with the provider's
    last word, when it was opened and closed, and the order id and uuid
    Heleket's cabinet finds it by (R14-002)."""
    target = 9602
    admin = Phone(ADMIN)
    with nobody(target):
        store.join(target, "Анна")
        paid = store.payment_open(target, "pro", 12, 200)
        store.payment_invoice(paid, "uuid-9602", "https://pay.example/9602")
        assert store.pay(paid, lambda u: {"text": "оплачено"}, "paid_over") is not None
        row = store.payment(paid)
        for typed in (f"{paid}", f"#{paid}", f"№{paid}"):
            (text,) = admin.send(f"/invoice {typed}")
            for said in (f"#{paid}", "Анна", f"<code>{target}</code>", f"/user_{target}",
                         "Pro на 12 месяцев", "$200", "оплачен", "paid_over",
                         f"tgparser-{paid}-{row['at']}", "uuid-9602",
                         texts._when(row["at"], year=True), texts._when(row["done"], year=True)):
                assert said in text, (typed, said, text)
            assert "pay.example" not in text, "not the page, which can show the payer's wallet"
            assert "—" not in text and balanced(text)
        assert admin.send("/invoice") == [texts.INVOICE_USAGE]
        assert admin.send("/invoice 99999999") == [texts.invoice_not_found("99999999")]
        assert admin.send("/invoice abc") == [texts.INVOICE_USAGE]

        # A payer erased since: the invoice is still found, by its number.
        store.forget(target)
        (text,) = admin.send(f"/invoice {paid}")
        assert f"<code>{target}</code>" in text and "Анна" not in text and "оплачен" in text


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
        assert phone.send("/settings") == [texts.banned_notice(bot.support_team())], "turned away"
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


# --- /forget -----------------------------------------------------------------------

# Where the store keeps something under one person's id, table by column.
_THEIRS = (("users", "user_id"), ("profiles", "user_id"), ("user_days", "user_id"),
           ("marks", "user_id"), ("deliveries", "chat_id"), ("outbox", "chat_id"),
           ("takes", "user_id"), ("groups", "owner"))


def _kept_of(user_id: int) -> dict[str, int]:
    """How many rows each table keeps under this person's id."""
    db = store.conn()
    return {table: db.execute(f"SELECT COUNT(*) FROM {table} WHERE {column} = ?",
                              (user_id,)).fetchone()[0] for table, column in _THEIRS}


def test_forget_erases_one_person_on_request_and_keeps_their_payments():
    """A deletion request (R12-004): `/forget` shows what goes and what
    stays, with a button, and nothing goes before it. Then every row that is
    theirs alone goes, in one transaction — their record, profiles, own
    numbers, «Отписал», the cards written down as theirs and what was still
    owed to them, counted skipped as a ban counts it — and nothing of anyone
    else's: the order, the other reader's card and mark, the counters of
    /stats. Their payments stay for the accounts, keyed by the id alone,
    without the link to the provider's page; an open invoice is closed."""
    target, other = 9501, 9502
    admin = Phone(ADMIN)
    with nobody(target, other):
        set_up(target)
        set_up(other)
        phone = Phone(target)  # Анна, @u9501
        phone.send("/me")
        source = "telegram:-1009501"
        order_id = store.insert_order(f"forget fixture {gibberish(9501)}",
                                      dict(ORDER, **MATCHED, source=source), ["l"])
        for reader, message_id in ((target, 11), (other, 12)):
            store.record_delivery(order_id, reader, 0, message_id, ["cards"])
            store.mark(order_id, reader, True, ["pitched"])
        paid = store.payment_open(target, "plus", 1, 10)
        store.payment_invoice(paid, "inv-paid", "https://pay.example/paid")
        assert store.pay(paid, lambda u: {"text": "оплачено"}, "paid") is not None
        waiting = store.payment_open(target, "plus", 3, 25)
        store.payment_invoice(waiting, "inv-open", "https://pay.example/open")
        store.outbox_skip(target)  # the payment's notice: not what is checked here
        later = store.insert_order(f"forget later {gibberish(9502)}",
                                   dict(ORDER, **MATCHED, source=source), ["l"])
        store.outbox_add([target, other], batch=f"order:{later}", order_id=later)
        draft = store.broadcast_draft(ADMIN, "Привет")
        assert store.broadcast_send(draft, [target]) == 1
        pitched = store.stats_between(store.day(), store.day())[source]["pitched"]
        skipped = store.delivery_stats(store.day(), store.day()).get("delivery:skipped", 0)
        before = _kept_of(target)
        assert all(before[t] for t in ("users", "profiles", "user_days", "marks", "deliveries",
                                       "outbox")), before

        assert admin.send("/forget") == [texts.user_usage("forget")]
        assert "Не нашёл" in admin.send("/forget @nosuchname")[0]
        (preview,) = admin.send("/forget @U9501")
        shown = admin.last
        assert "Анна @u9501" in preview and "<code>9501</code>" in preview, \
            "the admin sees it is the right person"
        for said in ("Сотру", "профили настроек: 1", "отметки «Отписал»: 1", "Оставлю",
                     "платежи: 2", "ссылка на страницу оплаты", "открытый счёт: 1"):
            assert said in preview, (said, preview)
        assert "—" not in preview and "–" not in preview
        assert _kept_of(target) == before, "nothing is erased before the tap"
        data = [b.callback_data for b in admin.buttons()]
        assert data[0].startswith("forget:9501:1:") and data[1:] == ["forget:9501:0"], data
        assert all(len(d.encode()) <= 64 for d in data)

        admin.tap(texts.FORGET_BUTTON)
        assert _kept_of(target) == dict.fromkeys(before, 0), _kept_of(target)
        assert store.find_user("9501") is None and store.find_user("@u9501") is None
        answer = admin.text(shown)
        assert "стёрт" in answer and "<code>9501</code>" in answer, answer
        assert "Анна" not in answer and "u9501" not in answer, \
            "the confirmation is replaced: the admin's chat keeps no name either"
        assert not admin.buttons(shown), "and its buttons are gone"

        # Nobody else's: the order, the other reader's card, mark and queue.
        assert store.get_order(order_id) and store.get_order(later)
        assert store.delivered(order_id, other) and store.marked(order_id, other)
        assert [r["chat_id"] for r in store.conn().execute(
            "SELECT chat_id FROM outbox WHERE order_id = ?", (later,))] == [other]
        assert store.stats_between(store.day(), store.day())[source]["pitched"] == pitched, \
            "a count of /stats holds no name, and keeps theirs"
        assert store.delivery_stats(store.day(), store.day())["delivery:skipped"] \
            == skipped + 2, "what was owed to them is counted skipped, as a ban counts it"
        assert (store.broadcast(draft)["skipped"], store.broadcast(draft)["state"]) \
            == (1, "done"), "and a broadcast whose last row was theirs is reported, and done"
        kept = store.conn().execute(
            "SELECT * FROM payments WHERE user_id = ? ORDER BY id", (target,)).fetchall()
        assert [(r["invoice"], r["plan"], r["months"], r["usd"], r["status"]) for r in kept] \
            == [("inv-paid", "plus", 1, 10, "paid"), ("inv-open", "plus", 3, 25, "expired")]
        assert all(r["url"] is None for r in kept), "no link to a page that shows the payer"

        # A card that was in the air writes nothing of them down.
        store.record_delivery(later, target, 0, 13, ["cards"], outbox_id=10**9)
        assert _kept_of(target) == dict.fromkeys(before, 0)
        assert texts.forget_nothing(target) in admin.send("/forget 9501")
        # A tap on a copy of the confirmation erases nothing twice.
        admin.press("forget:9501:1", message_id=shown)
        assert admin.text(shown) == texts.forget_nothing(target)

        # Back again, they are a new user like any other.
        phone.send("/start")
        assert store.user(target) is not None and not store.user(target).set_up

    # «Отмена» erases nothing, and an admin is never erased.
    with nobody(9503):
        set_up(9503)
        admin.send("/forget 9503")
        admin.tap(texts.FORGET_CANCEL)
        assert admin.text() == texts.FORGET_CANCELLED and store.user(9503) is not None
    assert admin.send(f"/forget {ADMIN}") == [texts.forget_admin(ADMIN)]


def test_forget_keeps_a_banned_person_banned_and_nothing_else_of_them():
    """The ban is a row of `users`, and a person with none who presses
    /start is new, with a new trial: a banned one keeps a row with the id and
    the ban, and nothing that says who they are."""
    target = 9504
    admin = Phone(ADMIN)
    with nobody(target):
        set_up(target)
        Phone(target).send("/me")
        admin.send(f"/ban {target}")
        (preview,) = admin.send(f"/forget {target}")
        assert "бан" in preview, preview
        admin.tap(texts.FORGET_BUTTON)
        row = store.conn().execute("SELECT * FROM users WHERE user_id = ?", (target,)).fetchone()
        assert row["banned"] and row["set_up"], "banned, and the trial is not to be had again"
        assert (row["name"], row["username"], row["settings"]) == (None, None, "{}")
        assert row["active"] == row["joined"]
        assert not any(n for t, n in _kept_of(target).items() if t != "users")
        assert texts.forget_nothing(target) in admin.send(f"/forget {target}")
        assert Phone(target).send("/start") == [texts.banned_notice(bot.support_team())], \
            "still turned away"


def test_an_old_forget_confirmation_erases_nothing_that_changed_since():
    """A preview an admin left untapped erased, days later, whatever was
    there by then — a plan paid for since included — and never said a paid
    plan goes with the person (R13-002). The preview names the plan, until
    when and where it came from, and the payments paid and open; its button
    carries a stamp of what it showed, and a tap whose stamp no longer holds
    erases nothing and says to look again."""
    target = 9531
    admin = Phone(ADMIN)
    with nobody(target):
        store.join(target, "Анна")
        store.save_settings(target, everything())
        store.finish_setup(target, users.TRIAL_PLAN, users.TRIAL_DAYS)
        Phone(target).send("/me")
        (preview,) = admin.send(f"/forget {target}")
        old = admin.last
        assert "пробный" in preview and "Plus" in preview, preview
        stale = [b.callback_data for b in admin.buttons(old)][0]

        # They changed their mind and paid for a year of Pro.
        paid = store.payment_open(target, "pro", 12, 200)
        store.payment_invoice(paid, "uuid-9531", "https://pay.example/9531")
        assert store.pay(paid, lambda u: {"text": "оплачено"}, "paid") is not None
        store.payment_open(target, "plus", 1, 10)
        until = store.user(target).paid_until

        admin.press(stale, message_id=old)
        assert admin.text(old) == texts.forget_stale(target), admin.text(old)
        assert not admin.buttons(old), "the old buttons are gone"
        me = store.user(target)
        assert me is not None and \
            (me.plan, me.paid_until, me.next_plan) == ("plus", until, "pro"), \
            "nothing is erased: the year they paid for, after the trial, is theirs"
        admin.press(f"forget:{target}:1", message_id=old)
        assert store.user(target) is not None, "nor by a button of before the stamp"

        # Looked at again, the preview says what the tap would destroy.
        (preview,) = admin.send(f"/forget {target}")
        for said in ("потом <b>pro</b>", texts._when(until, year=True), f"оплачен, счёт #{paid}",
                     "оплачено: 1", "открытый счёт: 1"):
            assert said in preview, (said, preview)
        assert "—" not in preview and "–" not in preview
        admin.tap(texts.FORGET_BUTTON)
        assert store.user(target) is None, "a fresh preview's tap erases"


def test_forget_waits_for_a_running_team_group_and_takes_an_ended_one_along():
    """A Team group whose feed goes to a chat is read by other people:
    its owner is not erased until its plan is ended (/plan <chat id> free).
    A group that no longer runs, or was never added, goes with its owner,
    with everything kept under its chat. A member's «Беру» is let go."""
    from tests import test_team as team

    owner, member, chat = 9511, 9512, -100_951_100
    admin = Phone(ADMIN)
    with team._team(owner, member, chats=(chat,)):
        set_up(owner)
        set_up(member)
        group = team._bound(owner, chat)
        unbound = store.pay(store.payment_open(owner, "team", 1, users.PRICES[("team", 1)]),
                            lambda g: {"text": "оплачено"}, "test")
        order_id, _ = team._order("forget")
        store.record_delivery(order_id, chat, 0, 21, ["cards"])
        store.take(chat, order_id, member, "Мария", True)
        took = store.group_counts(store.day(), store.day())["took"]

        (refused,) = admin.send(f"/forget {owner}")
        assert f"/plan {chat} free" in refused and not admin.buttons(), refused
        assert store.user(owner) is not None

        admin.send(f"/forget {member}")
        admin.tap(texts.FORGET_BUTTON)
        assert store.taken(chat, order_id) is None, "the card is free again in the group"
        assert store.group_counts(store.day(), store.day())["took"] == took - 1
        assert store.group(group.group) is not None, "and the group is untouched"

        admin.send(f"/plan {chat} free")
        (preview,) = admin.send(f"/forget {owner}")
        assert "его группы: 2" in preview, preview
        admin.tap(texts.FORGET_BUTTON)
        assert store.group(group.group) is None and store.group(unbound.group) is None
        for table, column in (("profiles", "user_id"), ("user_days", "user_id"),
                              ("deliveries", "chat_id"), ("outbox", "chat_id")):
            assert not store.conn().execute(f"SELECT 1 FROM {table} WHERE {column} = ?",
                                            (chat,)).fetchone(), table
        assert store.conn().execute("SELECT COUNT(*) FROM payments WHERE user_id = ?",
                                    (owner,)).fetchone()[0] == 2, "its payments stay"


def test_forget_takes_an_old_subscriber_off_the_old_list_too():
    """`subscribers` is read into `users` at every start: a subscriber of the
    old feed erased from `users` alone would be back, and invited, after the
    next restart."""
    with tempfile.TemporaryDirectory() as tmp:
        path = f"{tmp}/old-feed.db"
        old = sqlite3.connect(path)
        old.execute("CREATE TABLE subscribers (user_id INTEGER PRIMARY KEY,"
                    " added_at INTEGER NOT NULL)")
        old.executemany("INSERT INTO subscribers VALUES (?, ?)",
                        [(9521, 1_700_000_000), (9522, 1_700_000_100)])
        old.commit()
        old.close()
        with other_database(path):
            assert store.user(9521).legacy
            admin = Phone(ADMIN)
            assert "старой ленты" in admin.send("/forget 9521")[0]
            admin.tap(texts.FORGET_BUTTON)
            store.connect()  # a restart reads the old list again
            assert store.user(9521) is None and [u.id for u in store.to_invite()] == [9522]


# --- /plan -------------------------------------------------------------------------

def test_plan_sets_only_a_plan_there_is():
    target = 9301
    admin = Phone(ADMIN)
    with nobody(target):
        set_up(target)
        assert admin.send("/plan") == [texts.PLAN_USAGE]
        (refused,) = admin.send("/plan 9301 gold")
        assert refused == texts.plan_unknown("gold") and "Планы: free, plus, pro, team." in refused, \
            refused
        assert store.user(target).plan == READER_PLAN, "and nothing changed"
        assert "Не нашёл" in admin.send("/plan 9302 free")[0]
        assert admin.send("/plan 9301") == [texts.plan_shown(store.user(target))]
        assert "и так план" in admin.send(f"/plan 9301 {READER_PLAN}")[0]
        # A plan given for a term ends then; the default one never does.
        (answer,) = admin.send("/plan 9301 plus 30")
        assert answer.startswith("✅ План") and store.user(target).plan == "plus"
        assert abs(store.user(target).paid_until - store.now() - 30 * users.DAY) < 60
        assert admin.send("/plan 9301 plus 0") == [texts.PLAN_DAYS]
        assert admin.send("/plan 9301 plus 30 days") == [texts.PLAN_DAYS]
        admin.send("/plan 9301 free 30")
        assert store.user(target).plan == "free" and store.user(target).paid_until is None
        # A group's plan is a group's: for a person it makes a new group of
        # theirs, and their own plan stays as it is.
        (answer,) = admin.send("/plan 9301 team 30")
        assert answer.startswith("Новая группа Team") and store.user(target).plan == "free"
        (given,) = store.groups_of(target)
        assert given.plan == "team" and abs(given.paid_until - store.now() - 30 * users.DAY) < 60
        with store.conn() as db:  # the fixture's numbers count no group of this one
            db.execute("DELETE FROM groups WHERE id = ?", (given.group,))
        # Another plan, once it exists in users.PLANS, is a line there and
        # nothing else.
        with patched(users, "PLANS", dict(users.PLANS, agency=users.Allows())):
            (answer,) = admin.send("/plan 9301 AGENCY")
            assert answer.startswith("✅ План") and store.user(target).plan == "agency"
            assert "Планы: free, plus, pro, team, agency." in admin.send("/plan 9301")[0]
        assert store.user(target).allows == users.allows("free"), \
            "a plan the code no longer knows allows what free does"


def test_a_plan_given_is_told_in_the_language_of_whoever_got_it():
    ru, en = 9303, 9304
    admin = Phone(ADMIN)

    def told(chat):
        return [json.loads(r["body"]) for r in store.conn().execute(
            "SELECT body FROM outbox WHERE chat_id = ? AND batch = ? ORDER BY id",
            (chat, f"plan:{chat}"))]

    with nobody(ru, en):
        for chat, lang in ((ru, "ru"), (en, "en")):
            set_up(chat)
            store.set_lang(chat, lang)
            store.set_plan(chat, "free")
            assert not told(chat), "a plan set without the command tells nobody"
            admin.send(f"/plan {chat} plus 30")
            with texts.use(lang):
                (body,) = told(chat)
                assert body["text"] == texts.given_notice(store.user(chat)), body
        assert "Тебе выдан Plus" in told(ru)[0]["text"]
        said = told(en)[0]["text"]
        assert "You've been given Plus" in said and "until" in said, said
        # The same again and the plan's end say nothing; no end is said as such.
        admin.send(f"/plan {en} pro")
        admin.send(f"/plan {en} pro")
        admin.send(f"/plan {en} free")
        assert len(told(en)) == 2 and "no end date" in told(en)[1]["text"], told(en)
        # A paused feed is said, with its switch above the settings.
        store.set_flag(en, "paused", True)
        admin.send(f"/plan {en} plus")
        body = told(en)[2]
        assert "still paused" in body["text"], body
        assert len(body["markup"]["inline_keyboard"]) == 2, body
        # Nor is anyone written to who would not hear it.
        for flag in ("stopped", "banned"):
            store.set_flag(ru, flag, True)
            admin.send(f"/plan {ru} pro 7")
            assert store.user(ru).plan == "pro" and len(told(ru)) == 1, flag
            store.set_flag(ru, flag, False)
            admin.send(f"/plan {ru} free")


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


def test_an_admin_command_in_a_group_prints_nothing_there():
    """An admin is often in a customer's Team group, for support: a /users or
    /user typed there by habit must not show the group anyone's name, plan or
    numbers, nor /last the admins' cards. Every admin command answers in the
    admin's DM alone; in a group, only that it works there."""
    with alone():
        _fixture()
        typed = [f"/{name}" for name, _ in bot.ADMIN_COMMANDS] + [
            "/users топ", "/user 9102", "/user @boris", "/user_9102", "/plan 9102 pro 30",
            "/ban 9102", "/last 5", "/broadcast Привет"]
        for kind in ("group", "supergroup"):
            group = Phone(ADMIN, chat_type=kind)
            for command in typed:
                (answer,) = group.send(command)
                assert "в личке" in answer, (kind, command, answer)
                assert not any(word in answer for word in ("Борис", "boris", "9102", "free")), \
                    (kind, command, answer)
        boris = store.user(9102)
        assert not boris.banned and boris.plan == "free", "nothing done from the group either"
        assert not store.conn().execute("SELECT 1 FROM broadcasts").fetchone()
        (answer,) = Phone(ADMIN).send("/user 9102")
        assert "Борис" in answer, "the same command in the DM answers as before"


def test_an_admin_s_help_in_a_group_is_the_group_s_help():
    """/help works anywhere, and in a group it is everybody's: an admin who
    types it in a customer's Team group shows the group the users' part
    alone, never the admins' commands (R16-003). In the admin's DM, all of it."""
    for kind in ("group", "supergroup"):
        msg = Msg(user_id=ADMIN, chat_id=-1009, chat_type=kind)
        asyncio.run(bot.cmd_help(msg))
        (text,) = msg.replies
        assert "Команды" in text and "/users" not in text and "/forget" not in text, \
            (kind, text)
        assert text == bot._plain(bot.help_text(admin=False)), kind
    msg = Msg(user_id=ADMIN)
    asyncio.run(bot.cmd_help(msg))
    assert "/users" in msg.replies[-1] and "/forget" in msg.replies[-1]


# --- /broadcast -------------------------------------------------------------------

def _readers(first: int, n: int, set_up_too: int) -> list[int]:
    """`n` users from `first`, the first `set_up_too` of them set up for
    every card, the rest not set up: written in one go."""
    ids = list(range(first, first + n))
    store.conn().executemany(
        "INSERT INTO users (user_id, name, joined, active, set_up, plan) VALUES (?,?,?,?,?,?)",
        [(i, f"Reader {i}", store.now(), store.now(), int(k < set_up_too), READER_PLAN)
         for k, i in enumerate(ids)])
    store.conn().executemany(
        "INSERT INTO profiles (user_id, settings, at) VALUES (?,?,?)",
        [(i, everything().to_json(), store.now()) for i in ids])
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

        text = "/broadcast Привет! Новая ниша - видео"
        bold = MessageEntity(type="bold", offset=text.index("Новая"), length=len("Новая ниша"))
        (preview,) = admin.send(text, entities=[bold])
        assert "на паузе" in preview and "не закончил настройку" in preview, \
            "the preview says whom «all» takes in"
        assert "Получат 1000" in preview and preview.endswith(
            "Привет! <b>Новая ниша</b> - видео"), preview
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
            "⚠️ Не доставлено: 3 - Telegram не принял, подробности в /logs outbox",
            "Пропущено: 8 - с начала рассылки остановили бота, забанены или заблокировали его",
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
    assert "Пользователи: всего 12 · новых 0" in sent[0][1]
    assert "За период: карточка пришла 1 · сами заходили 1 · отмечали «Отписал» 1" in sent[0][1], \
        "yesterday's: Егор got a card, Борис used the bot and pressed «Отписал»"
    assert "Уходы и возвраты, раз: ⏸ пауза 0 · ⏹ стоп 0" in sent[0][1], \
        "and who left and came back"
