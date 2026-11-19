"""Users and their settings: /start and the setup it opens, /settings, /pause,
/resume, /stop, the ban, the old feed's subscribers, and who gets cards.

Most checks go through the real dispatcher with a fake phone: what a person
types and taps, and every screen as the bot leaves it — the filters, the
callback data, the edits in place and the answers to every tap are the parts
that otherwise only break in production.

Run through test_pipeline.py at the repo root.
"""

import asyncio
import json
import pathlib
import re
import sqlite3
import tempfile

from aiogram.exceptions import TelegramForbiddenError

from src.tgparser.core import facts, match, store, users
from src.tgparser.core import niches as catalog
from src.tgparser.core.config import cfg
from src.tgparser.delivery import account, texts
from src.tgparser.delivery import telegram as bot
from tests.helpers import (
    MATCHED,
    Phone,
    card_readers,
    everything,
    flush,
    forget_users,
    nobody,
    other_database,
    patched,
    set_up,
)


def chosen(phone: Phone) -> list[str]:
    """The labels marked chosen on the current screen — the choices, not the
    answer for orders without a budget or vacancies without a salary, one of
    which is marked either way."""
    answers = {texts.checked(label, True) for label in (texts.NO_BUDGET_SHOW, texts.NO_BUDGET_HIDE)}
    return [label for label in phone.labels()
            if label.startswith(texts.CHOSEN) and label not in answers]


def no_budget(phone: Phone) -> list[str]:
    """The two answers for orders without a budget — or vacancies without a
    salary — as the screen labels them."""
    answers = (texts.NO_BUDGET_SHOW, texts.NO_BUDGET_HIDE)
    return [label for label in phone.labels()
            if label.removeprefix(texts.CHOSEN + " ") in answers]


# --- the setup ---------------------------------------------------------------

def test_a_new_user_goes_through_every_setup_screen_to_done():
    """From /start to «Готово», with «Назад» and «Все направления» on the way:
    one message, edited in place, every tap answered, and what is stored is
    exactly what was tapped."""
    with nobody(6101):
        phone = Phone(6101)
        (greeting,) = phone.send("/start")
        assert "бесплатно" in greeting and "минуту" in greeting, "what it costs and takes"
        assert all(n.label.lower() in greeting for n in catalog.CATALOG), "and which niches"
        assert phone.labels() == [texts.START] and store.user(6101).set_up is False
        screen = phone.last

        phone.tap(texts.START)
        assert "Шаг 1 из 7" in phone.text() and texts.TITLES["sec"] in phone.text()
        assert phone.tap(texts.NEXT) == texts.NEED_SECTION, "no section, no step forward"
        assert "Шаг 1 из 7" in phone.text(), "and the screen stays where it was"
        phone.tap("📝 Заказы")
        phone.tap("💼 Вакансии")
        assert chosen(phone) == ["✅ Заказы", "✅ Вакансии"], "the current choice is marked"
        phone.tap(texts.NEXT)

        assert "Шаг 2 из 7" in phone.text() and texts.BACK in phone.labels()
        assert phone.tap(texts.NEXT) == texts.NEED_NICHE, "nor without a niche"
        phone.tap("💻 Разработка")
        phone.tap("🎨 Дизайн")
        phone.tap("🎬 Видео")
        phone.tap("✅ Дизайн")
        assert chosen(phone) == ["✅ Разработка", "✅ Видео"]
        phone.tap(texts.NEXT)

        assert "Шаг 3 из 7 · 💻 Разработка (1 из 2)" in phone.text()
        assert chosen(phone) == [f"{texts.CHOSEN} {texts.ALL_SUBS}"], "a niche starts whole"
        phone.tap("Фронтенд")
        phone.tap("Боты")
        assert chosen(phone) == ["✅ Фронтенд", "✅ Боты"], "narrowed, «все» no longer marked"
        phone.tap(texts.NEXT)
        assert "🎬 Видео (2 из 2)" in phone.text()
        phone.tap(texts.BACK)
        assert "💻 Разработка (1 из 2)" in phone.text(), "«Назад» goes back a step"
        assert chosen(phone) == ["✅ Фронтенд", "✅ Боты"], "with what was chosen there"
        phone.tap("✅ Боты")
        phone.tap(texts.NEXT)
        phone.tap("Монтаж")
        phone.tap(texts.ALL_SUBS)
        assert chosen(phone) == [f"{texts.CHOSEN} {texts.ALL_SUBS}"], "«Все» as a shortcut"
        phone.tap(texts.NEXT)

        assert "Шаг 4 из 7" in phone.text() and "Заказы с меньшим бюджетом" in phone.text()
        assert chosen(phone) == ["✅ Любой"], "any budget until told otherwise"
        phone.tap("от $300")
        assert "А заказы, где бюджет не указан?" in phone.text()
        assert no_budget(phone) == ["✅ Показывать", "Не показывать"], \
            "both answers, the one in force marked"
        phone.tap(texts.NO_BUDGET_HIDE)
        assert chosen(phone) == ["✅ от $300"]
        assert no_budget(phone) == ["Показывать", "✅ Не показывать"]
        assert phone.tap("✅ Не показывать") == "" and not store.user(6101).settings.show_no_budget, \
            "the marked one again changes nothing"
        phone.tap(texts.NEXT)

        assert "Шаг 5 из 7 · От какой зарплаты?" in phone.text()
        assert "за месяц" in phone.text() and "LinkedIn" in phone.text(), \
            "what it is held against, and what hiding the unnamed ones costs"
        assert chosen(phone) == ["✅ Любая"], "any salary until told otherwise"
        assert no_budget(phone) == ["✅ Показывать", "Не показывать"]
        phone.tap("от $2 000")
        phone.tap(texts.NO_BUDGET_HIDE)
        assert chosen(phone) == ["✅ от $2 000"]
        assert no_budget(phone) == ["Показывать", "✅ Не показывать"]
        assert store.user(6101).settings.min_budget_usd == 300, "the orders' budget is its own"
        phone.tap(texts.NO_BUDGET_SHOW)
        phone.tap(texts.NEXT)

        assert "Шаг 6 из 7 · Какой формат работы?" in phone.text()
        assert chosen(phone) == ["✅ Удалённо", "✅ Офис", "✅ Гибрид"], "every format at first"
        phone.tap("✅ Офис")
        phone.tap("✅ Гибрид")
        assert phone.labels()[:3] == ["✅ Удалённо", "🏢 Офис", "🔀 Гибрид"]
        assert phone.tap("✅ Удалённо") == texts.NEED_FORMAT, "the last format stays"
        assert chosen(phone) == ["✅ Удалённо"]
        phone.tap("🔀 Гибрид")
        phone.tap(texts.BACK)
        assert "Шаг 5 из 7" in phone.text() and chosen(phone) == ["✅ от $2 000"]
        phone.tap(texts.NEXT)
        phone.tap(texts.NEXT)

        assert "Шаг 7 из 7" in phone.text() and texts.MARKETS_NONE in phone.text()
        assert "«Дальше →»" in texts.MARKETS_NONE and texts.NEXT in phone.labels(), \
            "it names the button as the button reads"
        phone.tap("🇷🇺 Россия, ₽")
        phone.tap("🇧🇾 Беларусь, Br")
        phone.tap("🚫 Беларусь, Br")
        assert [x for x in phone.labels() if x.startswith(texts.LEFT_OUT)] == ["🚫 Россия, ₽"]
        phone.tap(texts.NEXT)

        summary = phone.text()
        for line in ("📝 Заказы и 💼 вакансии", "💻 Разработка: Фронтенд",
                     "🎬 Видео: все направления", "💰 Бюджет от $300\n",
                     "💵 Зарплата от $2 000 или не указана\n",
                     "🏠 Формат работы: удалённо, гибрид\n",
                     "🚫 Не показывать: Россия (₽)"):
            assert line in summary, (line, summary)
        assert "Дизайн" not in summary
        assert {texts.DONE, texts.CHANGE, texts.BACK} <= set(phone.labels())
        assert store.user(6101).set_up is False and not store.user(6101).gets_cards, \
            "nothing is sent before «Готово»"
        phone.tap(texts.DONE)

        assert "Готово, лента включена" in phone.text() and "/settings" in phone.text()
        assert "/me — твоя статистика" in phone.text(), "and where their numbers are"
        assert phone.edits and set(phone.edits) == {screen} and len(phone.sent) == 1, \
            "one message, edited in place all the way"
        user = store.user(6101)
        assert user.set_up and user.gets_cards and 6101 in [u.id for u in store.active_users()]
        assert user.settings == users.Settings(
            sections=["order", "vacancy"], niches={"dev": ["frontend"], "video": users.ALL},
            min_budget_usd=300, show_no_budget=False,
            min_salary_usd=2000, show_no_salary=True, exclude_formats=["office"],
            exclude_countries=["RU"], exclude_currencies=["RUB"],
        ), user.settings
        assert user.name == "Анна" and user.username == "u6101" and user.joined
        assert all(t in ("", texts.NEED_SECTION, texts.NEED_NICHE, texts.NEED_FORMAT)
                   for t in phone.toasts)


def test_the_summary_s_change_button_edits_one_part_and_comes_back():
    """«Изменить» on the summary opens the parts; a part changed there comes
    back to the summary, which still waits for «Готово»."""
    with nobody(6102):
        store.join(6102, "Борис")
        store.save_settings(6102, users.Settings(sections=["order"], niches={"design": users.ALL}))
        phone = Phone(6102)
        phone.press("u:w:go:sum")
        assert texts.SUMMARY_HEAD in phone.text()
        phone.tap(texts.CHANGE)
        assert texts.CHANGE_HEAD in phone.text() and texts.BACK in phone.labels()
        assert phone.labels()[:4] == [texts.PARTS[k] for k in ("sec", "nic", "bud", "mkt")]
        phone.tap(texts.PARTS["bud"])
        phone.tap("от $50")
        assert phone.labels()[-1] == texts.PART_DONE and texts.BACK not in phone.labels(), \
            "a part of one screen is left by «Готово», back to the summary"
        phone.tap(texts.PART_DONE)
        assert texts.SUMMARY_HEAD in phone.text() and "Бюджет от $50" in phone.text()
        phone.tap(texts.DONE)
        assert store.user(6102).set_up and store.user(6102).settings.min_budget_usd == 50


def test_only_vacancies_skip_the_budget():
    """The budget is about orders: with vacancies alone it is not asked, and
    the steps are counted without it."""
    with nobody(6103):
        phone = Phone(6103)
        phone.send("/start")
        phone.tap(texts.START)
        phone.tap("💼 Вакансии")
        assert "Шаг 1 из 6" in phone.text(), "counted as it will be walked"
        phone.tap(texts.NEXT)
        phone.tap("🎨 Дизайн")
        phone.tap(texts.NEXT)
        phone.tap(texts.NEXT)
        assert "Шаг 4 из 6 · От какой зарплаты?" in phone.text()
        phone.tap(texts.BACK)
        assert "🎨 Дизайн" in phone.text(), "and «Назад» skips it too"
        phone.tap(texts.NEXT)
        phone.tap(texts.NEXT)
        assert "Шаг 5 из 6 · Какой формат работы?" in phone.text()
        phone.tap(texts.NEXT)
        assert "Шаг 6 из 6 · Какие страны исключить?" in phone.text()
        phone.tap(texts.NEXT)
        assert "💰" not in phone.text(), "the summary has no budget line"
        assert "💵 Зарплата любая, в том числе не указанная" in phone.text()
        assert "🏠 Формат работы: любой" in phone.text()
        phone.tap(texts.DONE)
        phone.send("/settings")
        assert texts.PARTS["bud"] not in phone.labels(), "nor has the menu a budget part"
        assert phone.labels()[:5] == [texts.PARTS[k] for k in ("sec", "nic", "sal", "fmt", "mkt")]


def test_only_orders_skip_the_salary_and_the_format():
    """The salary and the work format are about vacancies: with orders alone
    neither is asked, shown in the summary or offered in the menu."""
    with nobody(6104):
        phone = Phone(6104)
        phone.send("/start")
        phone.tap(texts.START)
        phone.tap("📝 Заказы")
        assert "Шаг 1 из 5" in phone.text(), "counted as it will be walked"
        phone.tap(texts.NEXT)
        phone.tap("🎨 Дизайн")
        phone.tap(texts.NEXT)
        phone.tap(texts.NEXT)
        assert "Шаг 4 из 5 · От какого бюджета?" in phone.text()
        phone.tap(texts.NEXT)
        assert "Шаг 5 из 5 · Какие страны исключить?" in phone.text()
        phone.tap(texts.BACK)
        assert texts.TITLES["bud"] in phone.text(), "and «Назад» skips them too"
        phone.tap(texts.NEXT)
        phone.tap(texts.NEXT)
        assert "💵" not in phone.text() and "Формат" not in phone.text()
        phone.tap(texts.DONE)
        phone.send("/settings")
        assert phone.labels()[:4] == [texts.PARTS[k] for k in ("sec", "nic", "bud", "mkt")]
        # Vacancies turned on later: the parts appear, with nothing left out.
        phone.tap(texts.PARTS["sec"])
        phone.tap("💼 Вакансии")
        phone.tap(texts.PART_DONE)
        assert {texts.PARTS["sal"], texts.PARTS["fmt"]} <= set(phone.labels())
        assert "💵 Зарплата любая, в том числе не указанная" in phone.text()


# --- /settings ---------------------------------------------------------------

def test_every_part_of_settings_changes_only_that_part():
    start = users.Settings(sections=["order", "vacancy"],
                           niches={"dev": ["backend"], "video": users.ALL},
                           min_budget_usd=100, show_no_budget=True,
                           min_salary_usd=1000, show_no_salary=True, exclude_formats=["hybrid"],
                           exclude_countries=["UA"], exclude_currencies=["UAH"])
    with nobody(6110):
        set_up(6110, users.Settings.from_json(start.to_json()))
        phone = Phone(6110)

        def after(part: str, *taps: str) -> users.Settings:
            phone.send("/settings")
            assert texts.MENU_HEAD in phone.text() and texts.STATUS_ON in phone.text()
            phone.tap(texts.PARTS[part])
            for label in taps:
                phone.tap(label)
            assert texts.MENU_HEAD in phone.text(), "and the part leads back to the menu"
            return store.user(6110).settings

        def same_but(now: users.Settings, **changed) -> None:
            want = users.Settings.from_json(start.to_json())
            for key, value in changed.items():
                setattr(want, key, value)
            assert now == want, (now, want)

        same_but(after("sec", "✅ Вакансии", texts.PART_DONE), sections=["order"])
        assert phone.toasts[-1] == ""
        phone.send("/settings")
        phone.tap(texts.PARTS["sec"])
        assert phone.tap("✅ Заказы") == texts.NEED_SECTION, "the last section stays"
        assert chosen(phone) == ["✅ Заказы"]
        phone.tap("💼 Вакансии")
        phone.tap(texts.PART_DONE)

        same_but(after("nic", "🎨 Дизайн", texts.NEXT, texts.NEXT, "Презентации",
                       texts.NEXT, texts.PART_DONE),
                 niches={"dev": ["backend"], "design": ["presentations"], "video": users.ALL})
        phone.send("/settings")
        phone.tap(texts.PARTS["nic"])
        phone.tap("✅ Разработка")
        phone.tap("✅ Дизайн")
        assert phone.tap("✅ Видео") == texts.NEED_NICHE, "the last niche stays"
        phone.tap("💻 Разработка")
        phone.tap(texts.NEXT)
        phone.tap("Бэкенд")
        phone.tap(texts.NEXT)
        phone.tap(texts.PART_DONE)
        same_but(store.user(6110).settings)

        same_but(after("bud", "от $1 000", texts.NO_BUDGET_HIDE, texts.PART_DONE),
                 min_budget_usd=1000, show_no_budget=False)
        phone.send("/settings")
        phone.tap(texts.PARTS["bud"])
        phone.tap("от $100")
        phone.tap(texts.NO_BUDGET_SHOW)
        phone.tap(texts.PART_DONE)

        same_but(after("sal", "от $3 000", texts.NO_BUDGET_HIDE, texts.PART_DONE),
                 min_salary_usd=3000, show_no_salary=False)
        assert "💵 Зарплата от $3 000\n" in phone.text(), "the menu's summary says so"
        phone.send("/settings")
        phone.tap(texts.PARTS["sal"])
        phone.tap("от $1 000")
        phone.tap(texts.NO_BUDGET_SHOW)
        phone.tap(texts.PART_DONE)

        same_but(after("fmt", "✅ Офис", "🔀 Гибрид", texts.PART_DONE), exclude_formats=["office"])
        assert "🏠 Формат работы: удалённо, гибрид" in phone.text()
        phone.send("/settings")
        phone.tap(texts.PARTS["fmt"])
        phone.tap("🏢 Офис")
        phone.tap("✅ Гибрид")
        assert phone.labels()[-1] == texts.PART_DONE and texts.BACK not in phone.labels()
        phone.tap(texts.PART_DONE)

        same_but(after("mkt", "🇰🇿 Казахстан, ₸", "🚫 Украина, ₴", texts.PART_DONE),
                 exclude_countries=["KZ"], exclude_currencies=["KZT"])
        assert store.user(6110).gets_cards, "and nothing of it stopped the cards"


# --- pause, resume, stop, start ----------------------------------------------

def test_pause_resume_stop_and_start_again_survive_a_restart():
    with tempfile.TemporaryDirectory() as tmp, other_database(f"{tmp}/users.db"):
        def restart() -> None:
            store.connect()

        def state() -> tuple[bool, bool, bool]:
            user = store.user(6120)
            return user.paused, user.stopped, user.gets_cards

        phone = Phone(6120)
        assert phone.send("/pause") == [texts.NOT_SET_UP], "nothing to pause before setup"
        assert phone.send("/stop") == [texts.ALREADY_STOPPED]
        set_up(6120)

        assert phone.send("/pause") == [texts.PAUSED]
        assert "заказы и вакансии не приходят" in texts.PAUSED, "what stops, in the user's words"
        restart()
        assert state() == (True, False, False) and store.active_users() == []
        assert phone.send("/pause") == [texts.ALREADY_PAUSED]
        assert phone.send("/resume") == [texts.RESUMED]
        restart()
        assert state() == (False, False, True)
        assert phone.send("/resume") == [texts.ALREADY_ON]

        phone.send("/settings")
        menu = phone.last
        assert phone.tap(texts.PAUSE) == texts.PAUSED_TOAST
        assert texts.STATUS_PAUSED in phone.text() and texts.RESUME in phone.labels()
        restart()
        assert state() == (True, False, False)
        assert phone.tap(texts.RESUME, menu) == texts.RESUMED_TOAST, \
            "the menu drawn before the restart still works"
        assert state() == (False, False, True)

        kept = store.user(6120).settings
        assert phone.send("/stop") == [texts.STOPPED]
        assert "Хорошо" in texts.STOPPED and "/start" in texts.STOPPED
        assert dict(texts.COMMANDS)["stop"] == "больше ничего не присылать (настройки сохранятся)", \
            "the menu tells /stop from /pause"
        restart()
        assert state() == (False, True, False) and store.user(6120).settings == kept, \
            "stopped, with the settings kept"
        assert phone.send("/stop") == [texts.ALREADY_STOPPED]
        assert phone.send("/resume") == [texts.RESUMED], "/resume undoes /stop too"
        phone.send("/stop")

        (back,) = phone.send("/start")
        assert back.startswith(texts.WELCOME_BACK) and texts.MENU_HEAD in back
        assert "Лента снова включена" in texts.WELCOME_BACK
        assert "Разработка: все направления" in back, "their summary"
        assert {texts.PARTS["sec"], texts.PAUSE} <= set(phone.labels()), "and the menu"
        restart()
        assert state() == (False, False, True) and store.user(6120).settings == kept

        # Paused and then stopped: /start brings them back still paused, and
        # the menu says so and offers to resume.
        phone.send("/pause")
        phone.send("/stop")
        (back,) = phone.send("/start")
        assert texts.STATUS_PAUSED in back and texts.RESUME in phone.labels()
        assert back.startswith(texts.WELCOME_BACK_PAUSED) and "снова включена" not in back, \
            "and is not told the feed is on"
        phone.send("/stop")
        assert phone.send("/resume") == [texts.RESUMED]

        # Every one of those, counted on its day for the owner's report: a
        # /resume that undid a pause and a stop at once is one return.
        today = store.day()
        assert store.user_stats(today, today) == {
            "user:paused": 3, "user:stopped": 4, "user:resumed": 6}


def test_user_commands_belong_in_a_dm():
    with nobody(6121):
        group = Phone(6121, chat_type="supergroup")
        for command in ("/start", "/settings", "/pause", "/resume", "/stop"):
            assert group.send(command) == [texts.DM_ONLY], command
        assert store.user(6121) is None, "a group makes nobody a user"
        (help_,) = group.send("/help")
        assert "Что я умею" in help_, "/help answers anywhere"


def test_free_text_and_a_mistyped_command_get_told_where_things_are():
    with nobody(6122, 6123):
        # Not set up yet: the greeting and the setup it opens, as /start gives.
        newcomer = Phone(6122)
        greeting, _ = account.render(store.join(6122, "Анна"), account.WIZARD, "hi")
        for said in ("привет", "/settigns"):
            assert newcomer.send(said) == [greeting], said
            assert newcomer.labels() == [texts.START], said

        # Set up: where the buttons and the commands are — and the commands
        # themselves still answer as before, the catch-all being the last.
        set_up(6123)
        user = Phone(6123)
        for said in ("привет", "/settigns", "как настроить бюджет?"):
            assert user.send(said) == [texts.UNKNOWN], said
        assert user.send("/pause") == [texts.PAUSED]
        assert "Что я умею" in user.send("/help")[0]
        menu, _ = account.render(store.user(6123), account.EDIT, "menu")
        assert user.send("/settings") == [menu], "a command is never taken for free text"

        # In a group the bot is not the one spoken to.
        assert Phone(6123, chat_type="supergroup").send("привет") == []


# --- the ban -----------------------------------------------------------------

def test_a_banned_user_gets_a_short_refusal_and_nothing_else():
    with nobody(6130):
        set_up(6130)
        phone = Phone(6130)
        phone.send("/settings")
        menu = phone.last
        assert store.ban(6130) is True and store.ban(6130) is False, "a ban, said once"
        assert 6130 not in [u.id for u in store.active_users()], "no cards"
        assert not store.user(6130).gets_cards

        for command in ("/start", "/settings", "/pause", "/resume", "/stop", "/help",
                        "/status"):
            assert phone.send(command) == [texts.BANNED], command
        assert phone.send("привет") == [], "and to anything else, nothing at all"
        edits = len(phone.edits)
        assert phone.tap(texts.PAUSE, menu) == texts.BANNED
        assert phone.press("pitch:1:1") == texts.BANNED, "a card's button too"
        assert len(phone.edits) == edits and not store.user(6130).paused, "and nothing changes"

        assert store.ban(6130, False) is True
        assert phone.send("/pause") == [texts.PAUSED], "unbanned, it all works again"

    # An admin is never turned away: the owner cannot lock themselves out.
    admin = 7
    saved = store.user(admin)
    store.join(admin, "Ops")
    store.ban(admin)
    try:
        replies = Phone(admin).send("/help")
        assert replies and replies != [texts.BANNED]
    finally:
        store.ban(admin, False)
        if saved is None:
            forget_users(admin)


# --- the old feed's subscribers ----------------------------------------------

def test_the_old_subscribers_are_carried_over_and_invited_once():
    with tempfile.TemporaryDirectory() as tmp:
        path = f"{tmp}/old-feed.db"
        old = sqlite3.connect(path)
        old.execute("CREATE TABLE subscribers (user_id INTEGER PRIMARY KEY,"
                    " added_at INTEGER NOT NULL)")
        old.executemany("INSERT INTO subscribers VALUES (?, ?)",
                        [(6141, 1_700_000_000), (6142, 1_700_000_100), (6143, 1_700_000_200),
                         (6144, 1_700_000_300)])
        old.commit()
        old.close()

        sent: list[tuple[int, str, object]] = []

        async def telegram(chat_id, text, markup):
            if chat_id == 6143:
                # Blocked the bot since.
                raise TelegramForbiddenError(method=None, message="bot was blocked by the user")
            sent.append((chat_id, text, markup))
            return len(sent)

        with other_database(path):
            assert {u.id for u in store.to_invite()} == {6141, 6142, 6143, 6144}, \
                "every subscriber carried over, none lost"
            first = store.user(6141)
            assert first.legacy and not first.set_up and first.joined == 1_700_000_000
            assert not first.gets_cards, "and nothing is sent to them until they set up"
            # One came back on their own before the invitation went out.
            Phone(6144).send("/start")

            with patched(cfg, "dry_run", True):
                assert account.invite_old_subscribers() == 0
            assert store.outbox_waiting() == 0 and len(store.to_invite()) == 3, \
                "DRY_RUN queues nothing, and marks nothing as sent"

            assert account.invite_old_subscribers() == 3
            assert store.outbox_depth()["bulk"] == 3, \
                "queued in the outbox, after the cards, never sent in a loop of its own"
            assert account.invite_old_subscribers() == 0
            store.connect()  # a restart: the table is read again, the invitations not
            assert account.invite_old_subscribers() == 0
            store.set_flag(6142, "set_up", True)  # came back and set up before their turn
            flush(telegram)
            assert [c for c, *_ in sent] == [6141], \
                "never 6144, who came before it was queued, nor 6142, who set up before it went"
            assert not store.user(6143).reachable, "and who blocked the bot is marked so"
            text, markup = sent[0][1], sent[0][2]
            assert "Я обновился" in text and "Теперь я присылаю" in text and "минута" in text
            (button,) = markup.inline_keyboard[0]
            assert button.text == texts.START and button.callback_data == "u:w:go:sec"
            assert account.invite_old_subscribers() == 0
            flush(telegram)
            assert len(sent) == 1 and store.outbox_waiting() == 0, \
                "once each, whatever happens after"
            assert {r[0] for r in store.conn().execute("SELECT user_id FROM subscribers")} \
                == {6141, 6142, 6143, 6144}, "the old table is left as it was"
            assert store.count_users() == 4, "and read into users once, not once a start"

            phone = Phone(6141)
            phone.press("u:w:go:sec", message_id=999)
            assert "Шаг 1 из 7" in phone.text(), "the invitation's button opens the setup"


# --- who gets cards ----------------------------------------------------------

def test_cards_go_to_set_up_active_users_only():
    """A card goes only to users who finished setup and are not paused,
    stopped, banned or unreachable — whatever their settings — and to nobody
    who has not finished setup."""
    ids = (6150, 6151, 6152, 6153, 6154, 6155)
    with nobody(*ids):
        for user_id in ids:
            set_up(user_id)
        store.join(6156, "Не настроил")
        store.set_flag(6151, "paused", True)
        store.set_flag(6152, "stopped", True)
        store.ban(6153)
        store.set_flag(6154, "reachable", False)
        store.set_flag(6155, "set_up", False)

        assert [c for c in bot._destinations(MATCHED) if c in ids + (6156,)] == [6150]
        sent_to = []
        with patched(cfg, "dry_run", False):
            for tier in ("a", "v"):
                payload = dict(MATCHED, title="Заказ для всех", tier=tier,
                               section="vacancy" if tier == "v" else "order")
                order_id = store.insert_order(f"m3 interim {tier}", payload, ["l"])
                asyncio.run(bot.deliver(order_id, payload, ["l"]))
                sent_to += [chat for chat, _, _ in flush()]
        assert [c for c in sent_to if c in ids + (6156,)] == [6150, 6150], \
            "an order and a vacancy, to the one user who gets cards"
    forget_users(6156)


def test_a_user_who_blocked_the_bot_is_marked_unreachable_and_counted():
    """Telegram refusing a DM marks its user unreachable, counted for the
    owner's numbers rather than alerted one by one; their next message makes
    them reachable again."""
    import types as _types

    alerts = []

    async def refuse(chat_id, text, **_):
        raise TelegramForbiddenError(method=None, message="bot was blocked by the user")

    async def catch(text):
        alerts.append(text)

    today = store.day()
    before = store.user_stats(today, today).get("user:unreachable", 0)
    with card_readers(5777):
        with patched(bot, "bot", _types.SimpleNamespace(send_message=refuse)), \
                patched(bot, "alert", catch):
            asyncio.run(bot._send(5777, 0, "карточка"))
            assert not store.user(5777).reachable and 5777 not in \
                bot._destinations(MATCHED), "nothing is sent to them now"
            asyncio.run(bot._send(5777, 0, "карточка"))
            asyncio.run(bot._send(-100777, 5, "ответ на команду в группе"))
        assert alerts == [], "counted, not alerted"
        assert store.user_stats(today, today)["user:unreachable"] == before + 1, \
            "once per user, not once per refusal"
        Phone(5777).send("/help")
        assert store.user(5777).reachable and 5777 in bot._destinations(MATCHED), \
            "a message from them is the proof they unblocked it"


# --- a tap on an old screen --------------------------------------------------

def test_a_tap_on_an_old_screen_does_something_sensible():
    with nobody(6160, 6161):
        store.join(6160, "Вера")
        store.save_settings(6160, users.Settings(sections=["order"], niches={"dev": users.ALL}))
        phone = Phone(6160)

        assert phone.press("u:w:sub:video:editing:1") == texts.NICHE_GONE
        assert texts.TITLES["nic"] in phone.text(), "the screen where it can be chosen"
        assert store.user(6160).settings.niches == {"dev": users.ALL}, "and nothing added"
        assert phone.press("u:w:go:sub.video") == "" and texts.TITLES["nic"] in phone.text()

        for junk in ("u:w:sec:bogus:1", "u:w:bud:77", "u:w:sub:dev:uiux:1", "u:x:go:sec",
                     "u:w:sec:order:2", "u:w", "u:w:go:nowhere", "u:w:mkt:US:1",
                     "u:w:sal:77", "u:w:nos:2", "u:w:fmt:shift:1", "u:w:fmt:remote:2"):
            assert phone.press(junk) == texts.STALE, junk
            assert texts.SUMMARY_HEAD in phone.text(), "the screen the user would be on"
        assert store.user(6160).settings == users.Settings(
            sections=["order"], niches={"dev": users.ALL}), "and nothing changed by any"

        # The setup's own screens, from someone who has finished it: the menu.
        store.set_flag(6160, "set_up", True)
        for data in ("u:w:go:sum", "u:w:go:hi", "u:w:go:done"):
            phone.press(data)
            assert texts.MENU_HEAD in phone.text(), data
        phone.press("u:w:sec:vacancy:1")
        assert texts.part(texts.TITLES["sec"]) in phone.text() and \
            phone.labels()[-1] == texts.PART_DONE and \
            store.user(6160).settings.sections == ["order", "vacancy"], \
            "a setup screen's toggle still does what it says, as a part of the settings"

        # The budget, asked of someone with orders off: what comes after it.
        store.join(6161, "Глеб")
        store.save_settings(6161, users.Settings(sections=["vacancy"], niches={"video": users.ALL}))
        other = Phone(6161)
        other.press("u:w:go:bud")
        assert texts.TITLES["sal"] in other.text()
        # And the salary and the format of someone with vacancies off: the
        # setup goes on past them, a part of the settings goes home, and a
        # salary tapped on a screen drawn before is kept for when they are on.
        phone.press("u:e:sec:vacancy:0")
        phone.press("u:e:go:sal")
        assert texts.MENU_HEAD in phone.text()
        phone.press("u:e:go:fmt")
        assert texts.MENU_HEAD in phone.text()
        assert phone.press("u:e:sal:1000") == "" and texts.MENU_HEAD in phone.text()
        assert "💵" not in phone.text(), "no salary line with vacancies off"
        store.join(6162, "Орест")
        store.save_settings(6162, users.Settings(sections=["order"], niches={"dev": users.ALL}))
        third = Phone(6162)
        third.press("u:w:go:sal")
        assert texts.TITLES["mkt"] in third.text()
        third.press("u:w:go:fmt")
        assert texts.TITLES["mkt"] in third.text()
        forget_users(6162)

        # A screen Telegram will not edit any more comes as a new message; one
        # that would come out the same is left as it is.
        phone.fail_edit = "Bad Request: message can't be edited"
        sent = len(phone.sent)
        phone.press("u:e:go:menu")
        assert len(phone.sent) == sent + 1 and texts.MENU_HEAD in phone.sent[-1]
        phone.fail_edit = "Bad Request: message is not modified"
        phone.press("u:e:go:menu")
        assert len(phone.sent) == sent + 1, "not modified is not a failure"


def test_every_screen_fits_telegram_and_never_dead_ends():
    """Every button's data within Telegram's 64 bytes, every screen after the
    first with «Назад» — but a part of the settings of one screen, which has
    «Готово» back to where it was opened — every screen with a way on."""
    user = users.User(id=1, settings=users.Settings(
        sections=list(facts.SECTIONS),
        niches={n.key: [s.key for s in n.subs] for n in catalog.CATALOG}))
    walk = ["hi", "sec", "nic", *(f"sub.{n.key}" for n in catalog.CATALOG), "bud", "sal", "fmt",
            "mkt", "sum", "menu", "me"]
    for set_up_ in (False, True):
        user.set_up = set_up_
        for mode in (account.WIZARD, account.EDIT):
            for screen in walk + ["done"]:
                if (screen in ("hi", "sum") and mode == account.EDIT) or \
                        (screen in ("menu", "me") and mode == account.WIZARD):
                    continue
                text, markup = account.render(user, mode, screen)
                buttons = [b for row in markup.inline_keyboard for b in row]
                assert buttons, (mode, screen)
                for b in buttons:
                    assert len(b.callback_data.encode()) <= 64, b.callback_data
                    assert len(b.text) <= 40, b.text
                assert "tier" not in text and "payload" not in text
                first = screen in ("hi", "done", "me") or (screen == "menu" and set_up_)
                labels = [b.text for b in buttons]
                if mode == account.EDIT and screen in ("sec", "bud", "sal", "fmt", "mkt"):
                    # A part of one screen: «Готово» back home, nothing to go
                    # «Назад» to that «Готово» does not already reach.
                    assert markup.inline_keyboard[-1] == [account._button(
                        texts.PART_DONE, account.EDIT, "go", account.home(user))], screen
                    assert texts.BACK not in labels
                    continue
                assert first or texts.BACK in labels, (mode, screen)


# --- plans -------------------------------------------------------------------

def test_one_place_decides_what_a_plan_allows():
    free = users.allows("free")
    assert set(users.PLANS) == {"free"} and users.DEFAULT_PLAN == "free"
    assert free.sections == facts.SECTIONS and free.niches is None and free.filters, \
        "the one plan allows everything"
    assert users.allows("gold") == free and users.allows(None) == free, \
        "a plan nobody knows is the default's"
    assert users.User(id=1).plan == "free" and users.User(id=1).allows == free

    # Nothing else in the code checks a plan by its name.
    src = pathlib.Path(__file__).parent.parent / "src" / "tgparser"
    for path in src.rglob("*.py"):
        if path.name == "users.py" and path.parent.name == "core":
            continue
        code = path.read_text()
        assert not re.search(r"plan\s*(==|!=|\bin\b)|PLANS\[|[=!]=\s*[\"']free[\"']", code), path

    # And what it decides is what the screens follow: a plan with no filters
    # walks no budget and no countries, one with a niche at a time refuses a
    # second.
    with nobody(6170), patched(users, "PLANS", dict(
            users.PLANS, lite=users.Allows(sections=("order",), niches=1, filters=False))):
        store.join(6170, "Лайт")
        store.conn().execute("UPDATE users SET plan = 'lite' WHERE user_id = 6170")
        store.conn().commit()
        phone = Phone(6170)
        phone.press("u:w:go:sec")
        assert phone.labels()[:1] == ["📝 Заказы"] and "💼 Вакансии" not in phone.labels()
        phone.tap("📝 Заказы")
        phone.tap(texts.NEXT)
        phone.tap("🎬 Видео")
        assert phone.tap("🎨 Дизайн") == texts.TOO_MANY_NICHES
        phone.tap(texts.NEXT)
        phone.tap(texts.NEXT)
        assert texts.SUMMARY_HEAD in phone.text() and "💰" not in phone.text()
        assert "💵" not in phone.text() and "Формат" not in phone.text()


# --- the record and the settings ---------------------------------------------

def test_settings_are_stored_in_the_payload_s_own_keys_and_codes():
    """What M4's matching compares: the sections, niches and codes a post's
    facts carry, so a setting and a payload compare with no translation."""
    s = users.Settings()
    assert s.missing() == "sections" and not s.sections and s.min_budget_usd == 0
    assert s.show_no_budget and not s.exclude_countries, "nothing left out by default"
    assert s.min_salary_usd == 0 and s.show_no_salary and not s.exclude_formats, \
        "nor of the vacancies"
    users.set_section(s, "vacancy", True)
    users.set_section(s, "order", True)
    assert s.sections == ["order", "vacancy"] and s.missing() == "niches"
    users.set_niche(s, "video", True)
    users.set_niche(s, "dev", True)
    assert list(s.niches) == ["dev", "video"] and s.niches["dev"] == users.ALL
    users.set_sub(s, "dev", "bots", True)
    users.set_sub(s, "dev", "frontend", True)
    assert s.niches["dev"] == ["frontend", "bots"], "catalog order"
    users.set_sub(s, "dev", "frontend", False)
    users.set_sub(s, "dev", "bots", False)
    assert s.niches["dev"] == users.ALL, "none left of a niche still chosen is all of it"
    users.set_sub(s, "dev", "bots", True)
    users.set_sub(s, "dev", users.ALL, True)
    assert s.niches["dev"] == users.ALL
    users.set_niche(s, "dev", True)
    assert s.niches["dev"] == users.ALL, "turned on again, it keeps what it had"
    users.set_market(s, users.market("BY"), True)
    assert (s.exclude_countries, s.exclude_currencies) == (["BY"], ["BYN"])
    assert users.set_format(s, "hybrid", False) and users.set_format(s, "remote", False)
    assert s.exclude_formats == ["remote", "hybrid"], "the facts' order"
    assert not users.set_format(s, "office", False) and s.exclude_formats == ["remote", "hybrid"], \
        "the last format wanted stays"
    assert users.set_format(s, "remote", True) and s.exclude_formats == ["hybrid"]
    assert s.missing() is None

    for m in users.MARKETS:
        assert re.fullmatch(r"[A-Z]{2}", m.country) and m.currency in facts.RATES, m
    assert all(isinstance(b, int) for b in users.BUDGETS) and users.BUDGETS[0] == 0
    assert users.SALARIES[0] == 0 and list(users.SALARIES) == sorted(set(users.SALARIES))
    assert set(s.exclude_formats) <= set(facts.WORK_FORMATS)
    for section in s.sections:
        assert section in facts.SECTIONS
    for niche, subs in s.niches.items():
        assert niche in catalog.NICHES
        assert subs == users.ALL or set(subs) <= {x.key for x in catalog.NICHES[niche].subs}

    again = users.Settings.from_json(s.to_json())
    assert again == s and json.loads(s.to_json())["niches"] == {"dev": "*", "video": "*"}
    junk = users.Settings.from_json('{"sections": ["order", "smm"], "niches": {"dev": [],'
                                    ' "gone": ["x"]}, "min_budget_usd": "lots",'
                                    ' "show_no_budget": false, "exclude_countries": "RU",'
                                    ' "min_salary_usd": -5, "show_no_salary": "no",'
                                    ' "exclude_formats": ["office", "shift", "remote", "hybrid"]}')
    assert junk == users.Settings(sections=["order"], niches={"gone": ["x"]},
                                  show_no_budget=False), junk
    old = users.Settings.from_json('{"sections": ["vacancy"], "niches": {"dev": "*"}}')
    assert (old.min_salary_usd, old.show_no_salary, old.exclude_formats) == (0, True, []), \
        "settings saved before the vacancies' filters leave nothing out"
    assert junk.missing() == "niches", "a niche the catalog no longer has is no niche"
    assert users.Settings.from_json("not json") == users.Settings()


def test_the_user_record_keeps_who_they_are():
    with nobody(6180):
        assert store.seen_user(6180, "Кто-то") is None, "a command alone makes nobody a user"
        first = store.join(6180, "Дана", "dana")
        assert (first.name, first.username, first.plan) == ("Дана", "dana", "free")
        assert first.joined == first.active and first.reachable and not first.legacy
        store.conn().execute("UPDATE users SET active = 0 WHERE user_id = 6180")
        store.conn().commit()
        again = store.seen_user(6180, "Дана Н.", None)
        assert again.active >= first.joined and again.name == "Дана Н."
        assert again.username == "dana", "a name Telegram did not send is not forgotten"
        assert store.join(6180).joined == first.joined, "joined once"
        try:
            store.set_flag(6180, "plan", True)
        except ValueError:
            pass
        else:
            raise AssertionError("only the flags are flags")


# --- the menu and /help ------------------------------------------------------

def test_users_see_their_commands_and_admins_theirs_too():
    names = [name for name, _ in bot.PUBLIC_COMMANDS]
    assert names == ["start", "settings", "me", "pause", "resume", "help", "stop"]
    assert not set(names) & {n for n, _ in bot.ADMIN_COMMANDS}

    published = {}

    async def set_my_commands(commands, scope=None):
        published[type(scope).__name__ + str(getattr(scope, "chat_id", ""))] = \
            [c.command for c in commands]

    import types as _types
    with patched(bot, "bot", _types.SimpleNamespace(set_my_commands=set_my_commands)):
        asyncio.run(bot._publish_commands())
    assert published["BotCommandScopeAllPrivateChats"] == names
    assert published["BotCommandScopeAllGroupChats"] == ["help"]
    assert published["BotCommandScopeChat7"] == names + [n for n, _ in bot.ADMIN_COMMANDS]


def test_help_says_what_the_bot_does_in_russian():
    text = bot.help_text(admin=False)
    for words in ("Что я умею", "📝 Заказы", "💼 Вакансии", "бесплатн", "/settings"):
        assert words in text, words
    for n in catalog.CATALOG:
        assert n.label.lower() in text
    for name, _ in bot.PUBLIC_COMMANDS:
        assert f"/{name}" in text
    assert "/status" not in text and "Блок" not in text and "/stats" not in text, \
        "a user is not shown what only admins can do"
    admin = bot.help_text(admin=True)
    assert "/status" in admin and "Блок" in admin and admin.startswith(text)

    # Where the posts come from, said the same way here and in the greeting,
    # and true: forums and LinkedIn by their letters, not «рассылки бирж».
    greeting = texts.greeting()
    for words in ("Telegram", "Reddit", "Hacker News", "LinkedIn", "форумы"):
        assert words in text and words in greeting, words
    assert "бирж" not in text and "бирж" not in greeting
    assert "сразу" in greeting and "последние сутки" in greeting, \
        "what comes, when, and what the setup ends with"

    # «Отписал» is a mark for oneself, and every place that names it says so
    # in the same words: the answer to the tap, the menu, /help, /me.
    assert "только тебе" in texts.PITCH_ON and "только тебе" in text
    assert "«Отписал»" in dict(bot.PUBLIC_COMMANDS)["me"]
    assert "отклик клиенту отправлен" in text


# --- /me ---------------------------------------------------------------------

def test_me_counts_a_user_s_cards_and_marks_over_a_week_and_a_month():
    """The user's own numbers, as delivery and «Отписал» wrote them: today and
    in all in a line each, the week and the month by section — with its
    marks — niche and place; a range that adds nothing is left out."""
    reader = 6190
    feed = "telegram:-1006190"
    label = {n.key: f"{n.icon} {n.label}" for n in catalog.CATALOG}
    dev = dict(MATCHED, title="Бот на aiogram", source=feed, niches={"dev": ["bots"]})
    both = dict(dev, title="Лендинг с дизайном", niches={"dev": [], "design": []})
    vacancy = dict(dev, title="Дизайнер в штат", tier="v", section="vacancy",
                   niches={"design": []}, source="mail:li:42")
    phone = Phone(reader)

    def me() -> str:
        (answer,) = phone.send("/me")
        return answer

    try:
        assert texts.NOT_SET_UP in me(), "nothing to count before setup"
        with card_readers(reader), patched(cfg, "dry_run", False), \
                patched(store, "orders_since", lambda at: []):
            assert texts.ME_EMPTY in me() and phone.labels() == [texts.SETTINGS]
            orders = []
            for n, payload in enumerate((dev, both, vacancy)):
                orders.append(store.insert_order(f"me fixture {n} {payload['title']}",
                                                 payload, ["l"]))
                asyncio.run(bot.deliver(orders[-1], payload, ["l"]))
            assert sorted(c for c, _, _ in flush() if c == reader) == [reader] * 3
            settings = store.user(reader).settings
            assert store.mark(orders[1], reader, True,
                              match.counted(settings, both, "pitched", "telegram"))

            # A user of today: the week says what today cannot, and the month
            # and «всё время» would only say the week again.
            lines = me().split("\n")
            assert lines[0] == texts.ME_HEAD
            assert lines[2] == "<b>Сегодня:</b> 3 карточки · 📨 «Отписал»: 1 (33%)"
            week = lines.index("<b>За 7 дней:</b> 3 карточки · 📨 «Отписал»: 1 (33%)")
            assert lines[week + 1:] == [
                "📝 Заказы 2 (📨 1) · 💼 Вакансии 1",
                f"{label['dev']} 2 · {label['design']} 2",
                "💬 Telegram 2 · 📬 LinkedIn 1",
            ], lines

            # Older days, written as delivery would have: one 10 days ago, in
            # the month and not the week, and one 40 days ago, in neither.
            for ago, n in ((10, 5), (40, 100)):
                store.conn().executemany(
                    "INSERT INTO user_days (user_id, day, kind, n) VALUES (?,?,?,?)",
                    [(reader, store.day(-ago), kind, n)
                     for kind in ("cards", "cards:order", "cards:niche:video")])
            store.conn().commit()
            lines = me().split("\n")
            month = lines.index("<b>За 30 дней:</b> 8 карточек · 📨 «Отписал»: 1 (12%)")
            assert lines[month + 1:month + 4] == [
                "📝 Заказы 7 (📨 1) · 💼 Вакансии 1",
                f"{label['dev']} 2 · {label['design']} 2 · {label['video']} 5",
                "💬 Telegram 2 · 📬 LinkedIn 1",
            ], lines
            assert lines[-1] == "<b>За всё время:</b> 108 карточек · 📨 «Отписал»: 1 (1%)", \
                "everything since /start, in a line"
            assert len("\n".join(lines)) < 700

            store.mark(orders[1], reader, False)
            assert "«Отписал»: 0" in me() and "📨 1" not in me(), "a mark taken back is taken off"
            # A mark of today on a card of another week: no share to speak of.
            assert texts._marked(0, 1) == "📨 «Отписал»: 1" and "%" not in texts._marked(5, 0)
            store.set_flag(reader, "paused", True)
            assert "/resume" in me(), "and a paused feed says how to resume it"

            # The numbers are a screen of the settings: a tap to the menu and back,
            # in place.
            edits = len(phone.edits)
            phone.tap(texts.SETTINGS)
            assert texts.MENU_HEAD in phone.text() and texts.STATS in phone.labels()
            phone.tap(texts.STATS)
            assert texts.ME_HEAD in phone.text() and len(phone.edits) == edits + 2
    finally:
        store.conn().execute("DELETE FROM user_days WHERE user_id = ?", (reader,))
        store.conn().execute("DELETE FROM marks WHERE user_id = ?", (reader,))
        store.conn().execute("DELETE FROM stats WHERE source = ?", (feed,))
        store.conn().commit()
        forget_users(reader)


def test_me_says_what_the_user_s_filters_kept_from_them():
    """Of the posts of the last week in the user's sections and niches, how
    many each of their own filters kept back — counted off the orders when
    asked, each post once, under the first filter it fails."""
    reader = 6191
    mine = users.Settings(sections=["order", "vacancy"], niches={"dev": users.ALL},
                          min_budget_usd=300, show_no_budget=False, min_salary_usd=2000,
                          exclude_formats=["office"], exclude_countries=["RU"],
                          exclude_currencies=["RUB"])
    order = dict(MATCHED, budget_usd=500, currency="USD")
    job = dict(MATCHED, tier="v", section="vacancy", budget_usd=3000, work_format="remote")
    posts = [
        order,                                             # theirs
        dict(order, budget_usd=100),                       # budget
        dict(order, budget_usd=50, country="RU"),          # budget, before the country
        dict(order, budget_usd=None),                      # no_budget
        dict(order, country="RU"),                         # country
        dict(order, currency="RUB"),                       # currency
        dict(job, budget_usd=1000),                        # salary
        dict(job, work_format="office"),                   # format
        dict(job, budget_usd=None),                        # theirs: shown without a salary
        dict(order, niches={"design": []}, budget_usd=5),  # not their niche: nobody's filter
        dict(order, tier="b", budget_usd=5),               # doubtful: goes to nobody anyway
    ]
    rows = [{"id": n, "payload": json.dumps(p)} for n, p in enumerate(posts)]
    with nobody(reader), patched(store, "orders_since", lambda at: rows):
        set_up(reader, mine)
        user = store.user(reader)
        _, kept = account.own_numbers(user)
        assert kept == {"budget": 2, "no_budget": 1, "country": 1, "currency": 1,
                        "salary": 1, "format": 1}, kept
        phone = Phone(reader)
        (answer,) = phone.send("/me")
        lines = answer.split("\n")
        head = lines.index("🔎 <b>За 7 дней фильтры скрыли 7 объявлений:</b>")
        assert lines[head + 1:] == [
            "💰 бюджет ниже $300 — 2", "💰 бюджет не указан — 1", "💵 зарплата ниже $2 000 — 1",
            "🏠 формат работы — 1", "🌍 страна или валюта — 2",
            "Смягчить фильтры — в настройках.",
        ], lines
        assert texts.ME_EMPTY in answer, "no card yet, and why is right under it"
        assert phone.labels() == [texts.SETTINGS], "and the settings are a tap away"

        # Nothing kept back, nothing said; and a plan without the filters
        # keeps nothing back, whatever the settings say.
        store.save_settings(reader, everything())
        assert "🔎" not in phone.send("/me")[0]
        store.save_settings(reader, mine)
        with patched(users, "PLANS", dict(users.PLANS, lite=users.Allows(filters=False))):
            store.set_plan(reader, "lite")
            assert account.own_numbers(store.user(reader))[1] == {}

    # Asked for how far back the orders are kept, and no further.
    asked = []
    with nobody(reader), patched(store, "orders_since", lambda at: asked.append(at) or []):
        set_up(reader)
        account.own_numbers(store.user(reader))
    assert abs(asked[0] - (store.now() - texts.KEPT_DAYS * 86400)) < 5
    assert texts.KEPT_DAYS * 86400 <= store.CLAIM_KEEP, "no further back than orders are kept"
