"""The bar every screen is held to, checked over all of them at once.

`walk()` is one long session with the bot through the real dispatcher: a new
user's setup by the longest path and by the shortest, the odd turns, every
part of /settings, the commands, the cards of every kind and their buttons,
/me, and what the owner reads about the users. It returns every message and
every answer to a tap as a person saw it — a `Shot` each. The checks below
read that list, so a rule holds for a screen nobody thought to write a check
for; `scripts/screens.py` prints the same list for a person to read.

Run through test_pipeline.py at the repo root.
"""

import asyncio
import html
import inspect
import re
import tempfile
import time
from dataclasses import dataclass, field

from src.tgparser.core import niches as catalog
from src.tgparser.core import store, users
from src.tgparser.delivery import account, texts, texts_en
from src.tgparser.delivery import telegram as bot
from src.tgparser.sources.hn import store as hn_store
from src.tgparser.sources.mail import store as mail_store
from src.tgparser.sources.reddit import store as reddit_store
from src.tgparser.sources.telegram import store as tg_store
from tests.helpers import (
    Msg,
    Phone,
    args,
    balanced,
    flush,
    gibberish,
    other_database,
    patched,
    set_up,
)

# What a shot is of. A SCREEN is drawn with buttons and edited in place; an
# ANSWER is what a command or a line of text gets; a CARD is a post; NEWS is
# anything else that arrives by itself; a TAP is a button that answered and
# left the message as it was; OWNER is for the admins alone.
SCREEN, ANSWER, CARD, NEWS, TAP, OWNER = "screen", "answer", "card", "news", "tap", "owner"


@dataclass
class Shot:
    """One thing the bot showed: where in the walk, what the person did to
    see it, the text as sent (Telegram's HTML), the buttons' labels row by
    row, where the ones that open a link lead, and the answer the tap got —
    and whose chat it was, with the state their feed was in when it came."""

    part: str
    name: str
    how: str
    kind: str
    text: str
    rows: list[list[str]] = field(default_factory=list)
    urls: dict[str, str] = field(default_factory=dict)
    toast: str | None = None
    who: int = 0
    state: str = ""
    private: bool = True
    data: list[str] = field(default_factory=list)
    alert: bool = False       # the answer to the tap was a window to close
    unchanged: bool = False   # the tap left the message reading as it did

    @property
    def links(self) -> set[str]:
        return set(self.urls)

    @property
    def labels(self) -> list[str]:
        return [label for row in self.rows for label in row]


# The state a shot's reader was in, beside the feed's three (texts.ON and the
# two ways off): nobody the bot has met, someone still in the setup, someone
# who left before finishing it, someone banned.
NOBODY, IN_SETUP, LEFT, BANNED = "nobody", "setup", "left", "banned"


def _state(user_id: int) -> str:
    user = store.user(user_id)
    if user is None:
        return NOBODY
    if user.banned:
        return BANNED
    if not user.set_up:
        return LEFT if user.stopped else IN_SETUP
    return texts.feed_state(user)


# The feeds the walk's posts came from, as the cards name them.
FEEDS = {"reddit:forhire": "r/forhire", "telegram:-100555": "Фриланс | Заказы",
         "telegram:-100777": "Разработка: заказы и вакансии для своих",
         "hn:hiring": "HN · Who is hiring?", "mail:li": "LinkedIn · Remote"}

ORDER = dict(
    tier="a", section="order", title="Допилить REST API магазина", niches={"dev": ["backend"]},
    budget="1500$", budget_usd=1500, source="reddit:forhire", client="@someclient",
    stack=["Python", "FastAPI", "PostgreSQL"], red_flags=["сроки не названы"],
    description="Нужно допилить REST API интернет-магазина. Покрыть тестами. Сдать до пятницы.")
VACANCY = dict(
    tier="v", section="vacancy", title="Python-разработчик", niches={"dev": ["backend"]},
    company="Acme GmbH", work_format="hybrid", location="Берлин", budget="5000 €",
    budget_usd=5400, currency="EUR", budget_per="month", source="hn:hiring",
    stack=["Python", "Django"],
    description="Ищем бэкенд-разработчика в продуктовую команду. Полная занятость.")
# name -> (payload, the post's own words, its links)
POSTS = {
    "an order with a budget": (
        ORDER, "Hi! Need my shop API & tests finished by Friday. Budget $1500. DM me.",
        ["https://reddit.com/r/forhire/1"]),
    "an order with no budget": (
        dict(ORDER, title="Логотип для кофейни", niches={"design": ["brand"]}, budget=None,
             budget_usd=None, source="telegram:-100555", client="@coffee_owner", stack=None,
             red_flags=None, description="Нужен логотип и фирменный стиль для кофейни."),
        "Ищу дизайнера: логотип + фирстиль для кофейни. Пишите в лс с портфолио.",
        ["https://t.me/c/555/10"]),
    "an order in rubles": (
        dict(ORDER, title="Лендинг на Tilda", niches={"dev": ["frontend"]}, budget="50 000 ₽",
             budget_usd=550, currency="RUB", country="RU", source="telegram:-100555",
             stack=None, red_flags=None, client=None,
             description="Собрать лендинг по готовому макету на Tilda, адаптив."),
        "Нужен лендинг на тильде, бюджет 50к.", ["https://t.me/c/555/11"]),
    "an order paid by the hour": (
        dict(ORDER, title="Монтаж 10 Reels в неделю", niches={"video": []}, budget="$20/час",
             budget_usd=3200, budget_per="hour", stack=None, red_flags=None, client=None,
             description="Постоянный монтаж коротких видео для блога, 10 роликов в неделю."),
        "Looking for a video editor, $20/h, 10 reels a week.", ["https://reddit.com/r/forhire/2"]),
    "a vacancy": (
        VACANCY, "Acme GmbH | Berlin | Hybrid | Python backend engineer | 5000 EUR/month",
        ["https://news.ycombinator.com/item?id=1"]),
    "a vacancy that is only a title": (
        dict(tier="v", section="vacancy", niches={"design": []}, title="Senior Designer",
             company="Globex", location="United Kingdom", title_only=True, source="mail:li",
             description="Senior Designer\nGlobex\nUnited Kingdom"),
        "", ["https://www.linkedin.com/jobs/view/1"]),
    "an order posted in four places": (
        dict(ORDER, title="Парсер маркетплейса", source="telegram:-100555",
             description="Собрать парсер цен с маркетплейса, выгрузка в Google Sheets."),
        "Нужен парсер цен", ["https://t.me/c/555/12", "https://t.me/c/777/3",
                             "https://reddit.com/r/forhire/9", "https://t.me/c/888/4"]),
    "an order with a very long post": (
        dict(ORDER, title="CRM для автосервиса", source="telegram:-100555",
             description=("Нужна CRM для сети автосервисов: запись клиентов, склад запчастей, "
                          "отчёты. " * 6).strip()),
        ("Подробное ТЗ: " + "нужно сделать модуль записи, модуль склада, модуль отчётов, "
         "интеграцию с 1С. " * 40).strip(), ["https://t.me/c/555/13"]),
    "a remote vacancy with no salary": (
        dict(VACANCY, title="Motion-дизайнер", niches={"video": []}, budget=None,
             budget_usd=None, currency=None, work_format="remote", location=None,
             company="Studio 8", stack=None, source="telegram:-100555",
             description="В студию нужен моушн-дизайнер на постоянную занятость."),
        "Ищем моушн-дизайнера в штат, удалёнка.", ["https://t.me/c/555/14"]),
}

ANNA, BORIS, VERA, GALINA, SPAMMER, OWNER_ID = 880_001, 880_002, 880_003, 880_004, 880_009, 7

# The words the walk taps by and expects, and the language every phone's app
# is set to: Russian with no language at all, as the walk was first run; the
# English walk (walk_en) sets both.
T = texts
LANG: str | None = None


class _Walk:
    """The session being recorded: the shots so far and the part they are in."""

    def __init__(self) -> None:
        self.shots: list[Shot] = []
        self.part = ""
        self.taps = 0

    def add(self, name: str, how: str, kind: str, text: str, markup=None,
            toast: str | None = None, phone: Phone | None = None, who: int = 0) -> None:
        buttons = [b for row in (markup.inline_keyboard if markup else []) for b in row]
        who = phone.who.id if phone else who
        self.shots.append(Shot(
            self.part, name, how, kind, text,
            [[b.text for b in row] for row in (markup.inline_keyboard if markup else [])],
            {b.text: b.url for b in buttons if b.url}, toast, who,
            _state(who) if who else "", phone is None or phone.chat.type == "private",
            [b.callback_data for b in buttons if b.callback_data]))

    def screen(self, phone: Phone, name: str, how: str, toast: str | None = None) -> None:
        """The screen the phone is on now."""
        self.add(name, how, SCREEN, *phone.screens[phone.last], toast, phone)

    def tap(self, phone: Phone, label: str, name: str, how: str = "") -> None:
        found = [b for b in phone.buttons() if b.text == label]
        assert found, f"no «{label}» on the screen: {phone.labels()}"
        self.press(phone, found[0].callback_data, name, how or f"тап «{label}»")

    def press(self, phone: Phone, data: str, name: str, how: str,
              message_id: int | None = None) -> None:
        """A tap by what the button carries — one an older version drew, or
        one far up the chat — and the message as it reads after it."""
        message_id = message_id or phone.last
        before = phone.screens.get(message_id)
        toast = phone.press(data, message_id)
        self.add(name, how, SCREEN, *phone.screens[phone.last], toast, phone)
        self.shots[-1].alert = phone.alerts[-1]
        self.shots[-1].unchanged = phone.screens[phone.last] == before

    def say(self, phone: Phone, text: str, name: str, how: str = "") -> None:
        """What the bot answered to a message, a shot each."""
        before = set(phone.screens)
        got = phone.send(text)
        new = [phone.screens[i] for i in phone.screens if i not in before]
        for i, answer in enumerate(got):
            markup = next((m for t, m in new if t == answer), None)
            self.add(name + (f" ({i + 1})" if len(got) > 1 else ""), how or f"пишет «{text}»",
                     SCREEN if markup else ANSWER, answer, markup, phone=phone)
        if not got:
            self.add(name, how or f"пишет «{text}»", ANSWER, "", phone=phone)

    def arrived(self, phone: Phone, name: str) -> None:
        """What the outbox held for this person, a shot each: sent by itself."""
        mine = [(text, markup) for chat, text, markup in flush() if chat == phone.who.id]
        for i, (text, markup) in enumerate(mine, start=1):
            card = bool(markup) and T.POST_BUTTON in [
                b.text for row in _markup(markup).inline_keyboard for b in row]
            self.add(name + (f" ({i} из {len(mine)})" if len(mine) > 1 else ""),
                     "приходит само", CARD if card else NEWS, text, _markup(markup), phone=phone)


def _stored(payload: dict, text: str, links: list[str], hours: float) -> tuple[int, dict]:
    """The post as an order of `hours` ago, read out of its place ten minutes
    before that."""
    payload = dict(payload, posted_at=int(time.time() - hours * 3600 - 600))
    order_id = store.insert_order(f"ux {payload['title']} {gibberish(len(payload['title']))}",
                                  payload, links, text=text)
    store.conn().execute("UPDATE orders SET created_at = ? WHERE id = ?",
                         (store.now() - int(hours * 3600), order_id))
    store.conn().commit()
    return order_id, payload


def _markup(raw):
    """The outbox hands a keyboard over as it stored it; a shot reads one."""
    from aiogram.types import InlineKeyboardMarkup
    if raw is None or isinstance(raw, InlineKeyboardMarkup):
        return raw
    return InlineKeyboardMarkup.model_validate(raw)


def _first_run(w: _Walk) -> Phone:
    w.part = "A. Первый запуск: раздел, ниша, каждый фильтр вакансий"
    a = Phone(ANNA, "Анна", lang=LANG)
    w.say(a, "/start", "Приветствие")
    w.tap(a, T.START, "Разделы: ничего не выбрано")
    w.tap(a, T.NEXT, "Разделы: «Дальше» без выбора")
    w.tap(a, T.section_button("order", False), "Разделы: выбран один")
    w.tap(a, T.section_button("vacancy", False), "Разделы: другой вместо первого")
    w.tap(a, T.NEXT, "Ниши: ничего не выбрано")
    w.tap(a, T.NEXT, "Ниши: «Дальше» без выбора")
    first, second = a.labels()[:2]
    a.tap(first)
    w.tap(a, second, "Ниши: другая вместо первой", f"тап «{first}», затем «{second}»")
    w.tap(a, T.NEXT, "Направления ниши: все")
    one = next(x for x in a.labels() if x not in (T.BACK, T.NEXT)
               and T.ALL_SUBS not in x)
    w.tap(a, one, "Направления: отмечено одно")
    w.tap(a, T.NEXT, "Сводка: фильтры как есть")
    # The filters are no questions of the setup: each is opened from the
    # summary, and comes back to it. The budget is the orders' profile's,
    # which comes later (_settings).
    w.tap(a, T.PARTS["sal"], "Зарплата: как есть")
    w.tap(a, T.salary_button(2000), "Зарплата: выбран порог")
    a.tap(T.PART_TO_SUMMARY)
    w.tap(a, T.PARTS["fmt"], "Формат работы: любой",
          f"«{T.PART_TO_SUMMARY}», затем «{T.PARTS['fmt']}»")
    w.tap(a, T.format_button("remote", False), "Формат: только удалённо")
    w.tap(a, T.format_button("hybrid", False), "Формат: удалённо и гибрид")
    a.tap(T.format_button("hybrid", True))
    w.tap(a, T.format_button("remote", True), "Формат: снят последний — снова любой",
          "снял гибрид, затем тап по последнему отмеченному")
    a.tap(T.format_button("remote", False))
    a.tap(T.format_button("hybrid", False))
    a.tap(T.PART_TO_SUMMARY)
    w.tap(a, T.PARTS["mkt"], "Страны: никто не исключён",
          f"снова удалённо и гибрид, «{T.PART_TO_SUMMARY}», затем «{T.PARTS['mkt']}»")
    russia = users.market("RU")
    w.tap(a, T.market_button(russia, False), "Страны: исключена одна")
    a.tap(T.PART_TO_SUMMARY)
    w.tap(a, T.PARTS["src"], "Источники: никто не исключён",
          f"«{T.PART_TO_SUMMARY}», затем «{T.PARTS['src']}»")
    w.tap(a, T.place_button("reddit", False), "Источники: исключён один")
    # Every place but Telegram left out, then Telegram: it stays, and says why.
    for place in list(T.PLACES)[2:]:
        a.tap(T.place_button(place, False))
    w.tap(a, T.place_button("telegram", False), "Источники: последний исключить нельзя",
          "исключил все, кроме Telegram, затем тап по нему")
    for place in list(T.PLACES)[2:]:
        a.tap(T.place_button(place, True))
    w.tap(a, T.PART_TO_SUMMARY, "Сводка: все фильтры заданы")
    w.tap(a, T.BACK, "Сводка → «Назад»")
    a.tap(T.NEXT)
    w.tap(a, T.DONE, "Настройка закончена", f"«{T.NEXT}» к сводке, затем «{T.DONE}»")
    w.arrived(a, "Сразу после настройки")
    return a


def _shortest(w: _Walk) -> None:
    w.part = "B. Первый запуск: кратчайший путь"
    b = Phone(BORIS, "Борис", lang=LANG)
    b.send("/start")
    taps = 0
    for label in (T.START, T.section_button("order", False), T.NEXT):
        b.tap(label)
        taps += 1
    b.tap(b.labels()[0])
    w.tap(b, T.NEXT, "Направления единственной ниши", "…раздел «Заказы», первая ниша")
    w.tap(b, T.NEXT, "Сводка, когда вакансии выключены")
    taps += 3
    with patched(store, "orders_since", lambda at: []):
        toast = b.tap(T.DONE)
        taps += 1
        w.screen(b, "Готово", f"«{T.DONE}»: {taps} нажатий от /start", toast)
        w.arrived(b, "Сразу после настройки: за сутки ничего")
    w.taps = taps


def _odd_turns(w: _Walk) -> None:
    w.part = "C. Настройка: странные пути"
    c = Phone(VERA, "Вера", lang=LANG)
    w.say(c, "привет, как дела?", "Текст от того, кого бот ещё не видел")
    for command in ("/me", "/support", "/pause", "/resume", "/settings", "/stop", "/stop",
                    "/start"):
        again = " ещё раз" if w.shots[-1].name.startswith(command) else ""
        w.say(c, command, f"{command} до настройки{again}")
    c.tap(T.START)
    c.tap(T.section_button("vacancy", False))
    c.tap(T.NEXT)
    c.tap(c.labels()[2])
    w.tap(c, T.NEXT, "Только вакансии: направления", "…раздел «Вакансии», третья ниша")
    w.say(c, "/settings", "/settings посреди настройки")
    w.say(c, "а что дальше?", "Текст посреди настройки")
    w.say(c, "/start", "/start посреди настройки: вопросы уже отвечены")
    w.tap(c, T.PARTS["sal"], "Только вакансии: зарплата, бюджета в сводке нет")
    w.tap(c, T.NO_SALARY_HIDE, "Зарплата: без «не указана»")
    w.tap(c, T.PART_TO_SUMMARY, "Только вакансии: сводка")
    c.tap(T.BACK)
    w.tap(c, T.BACK, "Назад из середины", f"два раза «{T.BACK}»")
    w.press(c, "u:w:bud:99999", "Кнопка, которой бот не понимает", "тап по кнопке старой версии")
    w.press(c, "u:e:go:bud", "Кнопка фильтра, которого у него нет",
            "тап по старой кнопке «Бюджет»")


def _settings(w: _Walk, a: Phone) -> None:
    w.part = "D. Настройки после настройки"
    w.say(a, "/settings", "Меню: один профиль")
    w.tap(a, T.PARTS["sec"], "Разделы")
    w.tap(a, T.section_button("order", False), "Разделы: заказы вместо вакансий")
    w.tap(a, T.PART_DONE, "Меню профиля заказов")
    a.tap(T.PARTS["sec"])
    w.tap(a, T.section_button("vacancy", False), "Разделы: снова вакансии",
          f"«{T.PARTS['sec']}», затем «{T.section_button('vacancy', False)}»")
    a.tap(T.PART_DONE)
    w.tap(a, T.PARTS["nic"], "Ниши")
    other = next(x for x in a.labels() if not x.startswith(T.CHOSEN)
                 and x not in (T.PART_DONE, T.TO_SUBS))
    w.tap(a, other, "Ниши: другая вместо выбранной")
    w.tap(a, T.TO_SUBS, "Ниши → направления", f"«{T.TO_SUBS}»")
    a.tap(T.PART_DONE)
    for key in ("sal", "fmt", "mkt", "src"):
        w.tap(a, T.PARTS[key], f"Часть: {T.PARTS[key]}")
        toast = a.tap(T.PART_DONE)
    w.screen(a, "Меню после частей", f"«{T.PART_DONE}»", toast)
    # A second profile: past what the trial's plan allows, then on Pro.
    w.tap(a, T.NEW_PROFILE, "Новый профиль на Plus: тарифы")
    w.tap(a, T.buy_button("pro", 1), "Оплата ещё не подключена")
    store.set_plan(ANNA, "pro", store.now() + 30 * users.DAY)
    w.say(a, "/tariff", "/tariff на Pro")
    a.tap(T.TO_MENU)
    w.tap(a, T.NEW_PROFILE, "Новый профиль: раздел",
          f"«{T.TO_MENU}», затем «{T.NEW_PROFILE}»")
    w.tap(a, T.section_button("order", False), "Новый профиль: ниша")
    w.tap(a, a.labels()[0], "Новый профиль: направления")
    w.tap(a, T.PART_DONE, "Профиль из нескольких")
    w.tap(a, T.PARTS["bud"], "Бюджет: как есть")
    w.tap(a, T.budget_button(300), "Бюджет: выбран порог")
    w.tap(a, T.NO_BUDGET_HIDE, "Бюджет: без «не указан»")
    w.tap(a, T.PART_DONE, "Профиль: бюджет задан")
    w.tap(a, T.TO_MENU, "Меню: два профиля")
    a.tap(a.labels()[1])
    w.tap(a, T.DELETE_PROFILE, "Удалить профиль?",
          f"тап по профилю, затем «{T.DELETE_PROFILE}»")
    w.tap(a, T.DELETE_NO, "Профиль не удалён")
    a.tap(T.TO_MENU)
    w.tap(a, T.PAUSE, "Пауза кнопкой")
    w.tap(a, T.STATS, "Статистика: на паузе и пока пусто")
    a.tap(T.SETTINGS)
    w.tap(a, T.RESUME, "Лента включена кнопкой", f"«{T.SETTINGS}», затем «{T.RESUME}»")
    w.press(a, "u:w:go:sec", "Тап по старому приветствию",
            f"вверх по чату и «{T.START}»", min(a.screens))
    w.press(a, "u:e:sec:crypto:1", "Кнопка раздела, которого нет",
            "тап по кнопке старой версии")


def _commands(w: _Walk, a: Phone) -> None:
    w.part = "E. Команды"
    for command in ("/pause", "/pause", "/me", "/resume", "/resume", "/stop", "/stop",
                    "/pause", "/me", "/settings", "/start"):
        again = " ещё раз" if w.shots[-1].name == command else ""
        after = " после /stop" if command in ("/pause", "/me", "/settings") and \
            _state(ANNA) == T.STOPPED_STATE else ""
        w.say(a, command, command + again + after)
    a.send("/pause")
    a.send("/stop")
    w.say(a, "почему ничего не приходит?", "Текст от того, кто остановил ленту")
    w.tap(a, T.RESUME, "Лента включена кнопкой под ответом")
    a.send("/pause")
    a.send("/stop")
    w.say(a, "/start", "/start после /stop, а до него была пауза")
    w.say(a, "где заказы?", "Текст от того, кто на паузе")
    a.send("/resume")
    w.say(a, "/start", "/start у настроенного")
    w.say(a, "а где мои заказы?", "Текст от настроенного")
    w.say(a, "/orders", "Команда, которой нет")
    w.say(a, "/help", "/help")
    w.say(a, "/support", "/support")
    group = Phone(ANNA, "Анна", chat_type="group", lang=LANG)
    w.say(group, "/start", "/start в группе")
    w.say(group, "/settings", "/settings в группе")
    banned = Phone(SPAMMER, "Спамер", lang=LANG)
    banned.send("/start")
    store.ban(SPAMMER)
    w.say(banned, "/start", "Команда от забаненного")
    w.say(banned, "почему?", "Текст от забаненного")
    w.add("Тап от забаненного", f"тап «{T.START}» под старым приветствием", TAP, "",
          toast=banned.press("u:w:go:sec", min(banned.screens)), phone=banned)
    w.shots[-1].alert = banned.alerts[-1]
    if T is texts:
        # Only ever in Russian: the old feed's subscribers read nothing else.
        w.add("Приглашение подписчикам старой ленты", "приходит само, один раз", NEWS,
              texts.invitation(), account.setup_button(None))
    w.add("Меню команд Telegram", "кнопка «/» у поля ввода", ANSWER,
          "\n".join(f"/{name} — {about}" for name, about in T.COMMANDS))


def _cards(w: _Walk) -> Phone:
    w.part = "F. Карточки"
    set_up(GALINA)
    store.set_lang(GALINA, T.LANG)
    g = Phone(GALINA, "Галина", lang=LANG)
    ids = {}
    for name, (payload, text, links) in POSTS.items():
        ids[name], payload = _stored(payload, text, links, hours=0.1)
        asyncio.run(bot.deliver(ids[name], payload, links))
        for chat, card, markup in flush():
            if chat == GALINA:
                w.add(name, "приходит сама", CARD, card, _markup(markup), phone=g)
    order_id = ids["an order with a budget"]
    message_id = store.conn().execute(
        "SELECT message_id FROM deliveries WHERE order_id = ? AND chat_id = ?",
        (order_id, GALINA)).fetchone()[0]
    drawn = []

    async def redraw(order, chat_id, message, viewer):
        drawn.append(bot._card(order, store.get_order(order), viewer))

    with patched(bot, "_redraw", redraw):
        for data, name in ((f"pitch:{order_id}:1", "«Отписал»"),
                           (f"pitch:{order_id}:1", "«Отписал» на копии, что ещё не обновилась"),
                           (f"pitch:{order_id}:0", "Отметка снята"),
                           ("pitch:99999999:1", "«Отписал» на карточке старше недели")):
            before = len(drawn)
            toast = g.press(data, message_id)
            if len(drawn) > before:
                w.add(name, "тап под карточкой", CARD, *drawn[-1], toast, g)
            else:
                w.add(name, "тап под карточкой", TAP, "", toast=toast, phone=g)
            w.shots[-1].alert = g.alerts[-1]
        g.press(f"pitch:{order_id}:1", message_id)
    return g


def _own_numbers(w: _Walk, g: Phone) -> None:
    w.part = "G. /me"
    w.say(g, "/me", "/me в первый день")
    # A history: what the counters would hold after six weeks of cards.
    for ago, n in ((3, 12), (12, 30), (40, 55)):
        kinds = {"cards": n, "cards:order": n - n // 3, "cards:vacancy": n // 3,
                 "cards:niche:dev": n // 2, "cards:niche:design": n - n // 2,
                 "cards:src:telegram": n // 2, "cards:src:reddit": n // 4,
                 "cards:src:linkedin": n - n // 2 - n // 4, "pitched": n // 6,
                 "pitched:order": n // 6, "pitched:niche:dev": n // 6}
        store.conn().executemany(
            "INSERT INTO user_days (user_id, day, kind, n) VALUES (?,?,?,?)",
            [(GALINA, store.day(-ago), kind, k) for kind, k in kinds.items()])
    store.conn().commit()
    w.say(g, "/me", "/me через полтора месяца")
    strict = store.user(GALINA).settings
    strict.min_budget_usd, strict.show_no_budget = 1000, False
    strict.min_salary_usd, strict.show_no_salary = 5000, False
    strict.exclude_formats = ["office", "hybrid"]
    users.set_market(strict, users.market("RU"), True)
    store.save_settings(GALINA, strict)
    w.say(g, "/me", "/me, когда фильтры что-то скрыли", "пишет «/me» со строгими фильтрами")
    w.tap(g, T.SETTINGS, "Из статистики в настройки")
    g.send("/stop")
    w.say(g, "/me", "/me у того, кто остановил ленту")
    g.send("/resume")


def _owner(w: _Walk) -> None:
    w.part = "H. Что видит владелец"
    admin = Msg(user_id=OWNER_ID, chat_id=OWNER_ID)
    calls = (("/stats 7", bot.cmd_stats, "7"), ("/stats когорты", bot.cmd_stats, "когорты"),
             ("/users", bot.cmd_users, ""), ("/users тихие", bot.cmd_users, "тихие"),
             ("/users топ", bot.cmd_users, "топ"), ("/users чтото", bot.cmd_users, "чтото"),
             (f"/user {GALINA}", bot.cmd_user, str(GALINA)),
             (f"/user {VERA}", bot.cmd_user, str(VERA)),
             (f"/user {SPAMMER}", bot.cmd_user, str(SPAMMER)))
    for command, handler, said in calls:
        rich = []

        async def catch(chat_id, thread_id, content, rich=rich):
            rich.append(bot._plain(content))

        before = len(admin.replies)
        with patched(bot, "_send_rich", catch):
            asyncio.run(handler(admin, args(said)))
        # The first message is the one about the users; /stats goes on to the
        # feeds, which are not this walk's.
        w.add(command, f"админ пишет «{command}»", OWNER, (admin.replies[before:] + rich)[0])
    # A platform switched off and on again from the bot, with no deploy.
    with patched(bot, "source_names", lambda: ["telegram", "reddit"]):
        for command, handler, said in (("/off", bot.cmd_off, ""),
                                       ("/off reddit", bot.cmd_off, "reddit"),
                                       ("/on", bot.cmd_on, ""),
                                       ("/on reddit", bot.cmd_on, "reddit")):
            before = len(admin.replies)
            asyncio.run(handler(admin, args(said)))
            w.add(command, f"админ пишет «{command}»", OWNER, admin.replies[before])


_shots: list[Shot] | None = None
_shots_en: list[Shot] | None = None
_taps = 0


def _session(english: bool) -> _Walk:
    """The session, in a database of its own, so that what the walk leaves
    behind is nobody else's to trip over: in Russian with the owner's
    reports, or in English by a phone set to English — the same taps, by
    the English words, and no owner, whose view is Russian whoever reads it."""
    global T, LANG
    w = _Walk()
    T, LANG = (texts_en, "en") if english else (texts, None)
    try:
        with tempfile.TemporaryDirectory() as tmp, other_database(f"{tmp}/ux.db"), \
                patched(bot, "source_titles", lambda: FEEDS):
            for install in (tg_store, mail_store, reddit_store, hn_store):
                install.install()
            for hours, (payload, text, links) in enumerate(POSTS.values(), start=2):
                _stored(payload, text, links, hours)
            anna = _first_run(w)
            _shortest(w)
            _odd_turns(w)
            _settings(w, anna)
            _commands(w, anna)
            galina = _cards(w)
            _own_numbers(w, galina)
            if not english:
                _owner(w)
    finally:
        T, LANG = texts, None
    return w


def walk() -> list[Shot]:
    """Every shot of the Russian session, taken once a run."""
    global _shots, _taps
    if _shots is None:
        w = _session(english=False)
        _shots, _taps = w.shots, w.taps
    return _shots


def walk_en() -> list[Shot]:
    """Every shot of the English session, taken once a run."""
    global _shots_en
    if _shots_en is None:
        _shots_en = _session(english=True).shots
    return _shots_en


def both() -> list[tuple[list[Shot], object]]:
    """Each session with the words it was read in."""
    return [(walk(), texts), (walk_en(), texts_en)]


def _of(*kinds: str) -> list[Shot]:
    return [shot for shot in walk() if shot.kind in kinds]


# --- the bar -----------------------------------------------------------------

def _seen(shot: Shot) -> str:
    """A shot's words as a person reads them: no tags, no entities."""
    return html.unescape(re.sub(r"<[^>]+>", "", shot.text))


def _users_own(shots: list[Shot] | None = None) -> list[Shot]:
    """What a person was shown in their own chat with the bot: of the
    Russian session, or of `shots`."""
    return [shot for shot in (walk() if shots is None else shots)
            if shot.who and shot.private and shot.kind != OWNER]


# The words each language says a feed's state and the setup's steps in.
SAID = {
    texts: {"paused": "на паузе", "stopped": "остановлен", "nothing": ("ничего не присылаю",),
            "step": r"Шаг (\d+) из (\d+)", "step_word": "Шаг"},
    texts_en: {"paused": "paused", "stopped": "stopped",
               "nothing": ("won't send anything", "not sending anything"),
               "step": r"Step (\d+) of (\d+)", "step_word": "Step"},
}


def test_the_walk_sees_every_kind_of_screen():
    shots = walk()
    assert len(shots) > 110 and {s.kind for s in shots} == {SCREEN, ANSWER, CARD, NEWS, TAP, OWNER}
    assert len({(s.part, s.name) for s in shots}) == len(shots), "a name a shot"
    cards = [s for s in _of(CARD) if s.part.startswith("F.")]
    assert len(cards) >= len(POSTS), "every post of the walk came as a card"
    assert {s.state for s in _users_own()} >= {
        IN_SETUP, LEFT, BANNED, texts.ON, texts.PAUSED_STATE, texts.STOPPED_STATE}, \
        "and somebody read the bot in every state a user can be in"


def test_every_message_is_one_telegram_takes():
    """Balanced HTML within the limit: Telegram refuses the whole message over
    one tag left open, and the person sees nothing at all."""
    for shot in walk() + walk_en():
        if shot.kind == OWNER or shot.text.startswith("<h3>"):
            continue  # rich messages, checked where they are built
        assert balanced(shot.text), (shot.name, shot.text)
        assert bot._units(shot.text) <= 4096, shot.name


# How long a label may be by how many buttons share its row, in characters: a
# phone's width, with the mark a chosen one gains counted in (account.WIDE is
# where the screens' own grids break a row).
ROOM = {1: 34, 2: account.WIDE, 3: 10}


def test_a_row_of_buttons_fits_a_phone():
    """No label is cut off with «…», and no button says more than Telegram
    lets it carry."""
    for shot in walk() + walk_en():
        for row in shot.rows:
            assert len(row) in ROOM, (shot.name, row)
            for label in row:
                assert len(label) <= ROOM[len(row)], (shot.name, label, len(label))
        for data in shot.data:
            assert len(data.encode()) <= 64, (shot.name, data)
    assert ROOM[2] == account.WIDE


def test_no_answer_in_the_dm_is_a_dead_end():
    """Whatever a person writes, the answer has the next step under it: the
    setup for whoever has no feed, the settings — and the feed's switch when
    it is off — for whoever has one. Two are left with a command instead: who
    said «stop» before having a feed, and who is banned."""
    for shots, t in both():
        for shot in _users_own(shots):
            if shot.kind not in (SCREEN, ANSWER):
                continue
            if shot.state == BANNED:
                assert not shot.rows and shot.text == t.banned_notice(bot.support_team()), \
                    shot.name
            elif shot.state == LEFT:
                assert not shot.rows and "/start" in shot.text, shot.name
            elif shot.text.startswith("<h3>"):
                assert "/settings" in shot.text, "/help: the commands themselves, each a tap"
            else:
                assert shot.rows, (shot.name, shot.state, shot.text)
                if shot.state in (NOBODY, IN_SETUP):
                    assert not {t.SETTINGS, t.STATS, t.PAUSE} & set(shot.labels), \
                        (shot.name, "nothing of a feed is offered before there is one")


def test_the_feed_s_state_reads_the_same_on_every_screen():
    """On, paused or stopped — said first wherever the feed is spoken of,
    with one word for each and the stronger of the two when both are set; and
    the switch under it always points the other way."""
    for shots, t in both():
        words = SAID[t]
        paused, stopped = words["paused"], words["stopped"]
        off = {t.PAUSED_STATE: (paused, stopped), t.STOPPED_STATE: (stopped, paused)}
        seen = set()
        for shot in _users_own(shots):
            if shot.kind not in (SCREEN, ANSWER) or shot.state not in (t.ON, *off):
                continue
            labels, lines = set(shot.labels), shot.text.split("\n")
            if not {t.SETTINGS, t.STATS} & labels:
                continue  # a part of the settings: about the part alone
            seen.add(shot.state)
            if shot.state == t.ON:
                assert t.RESUME not in labels, shot.name
                assert paused not in shot.text and stopped not in shot.text, shot.name
                continue
            assert t.RESUME in labels and t.PAUSE not in labels, (shot.name, labels)
            said, other = off[shot.state]
            assert (said in shot.text or any(n in shot.text for n in words["nothing"])) \
                and other not in shot.text, (shot.name, shot.text)
            assert "/resume" in shot.text or shot.text.startswith(t.MENU_HEAD) \
                or t.RESUME in shot.text, (shot.name, "the way back is in the words too")
            if lines[0] in (t.MENU_HEAD, t.ME_HEAD):
                # The menu and the numbers: the state is the second line.
                assert said in lines[1], (shot.name, lines[1])
        assert seen == {t.ON, *off}, t.LANG
        for shot in _users_own(shots):
            if shot.text.startswith(t.MENU_HEAD):
                assert shot.text.split("\n")[1] in (
                    t.STATUS_ON, t.STATUS_PAUSED, t.STATUS_STOPPED), shot.name
                assert shot.labels[-1] in (t.PAUSE, t.RESUME), \
                    "the switch is the last button of the menu, whichever way it points"


def test_the_setup_is_three_questions_and_seven_taps():
    """The heading counts the same three questions whatever is chosen, the
    filters are no questions of it, and the shortest way from /start to the
    first cards stays as short as it is."""
    walk()
    assert _taps == 7, _taps
    for shots, t in both():
        steps = [(shot, *map(int, found)) for shot in _users_own(shots)
                 for found in re.findall(SAID[t]["step"], shot.text)]
        assert {total for _, _, total in steps} == {3} and {n for _, n, _ in steps} == {1, 2, 3}
        filters = [t.TITLES[key] for key in ("bud", "sal", "fmt", "mkt", "src")]
        for shot in _users_own(shots):
            if any(title in shot.text for title in filters):
                assert SAID[t]["step_word"] not in shot.text, shot.name
                assert shot.labels[-1] in (t.PART_TO_SUMMARY, t.PART_DONE), \
                    (shot.name, "a filter is left by one button, back to where it was opened")
            if shot.text.startswith(t.SUMMARY_HEAD) or t.SUMMARY_HEAD in shot.text:
                assert shot.labels[0] == t.DONE and shot.labels[-1] == t.BACK, shot.name
                assert set(shot.labels[1:-1]) <= {t.PARTS[k]
                                                  for k in ("bud", "sal", "fmt", "mkt", "src")}
                assert shot.state == IN_SETUP, \
                    "the summary is the setup's: the menu takes its place"


def test_a_tap_that_leaves_the_screen_as_it_was_says_why():
    """A refusal, a button that is no longer one: the message reads as before,
    so the answer is the only thing that happened."""
    for shots in (walk(), walk_en()):
        still = [shot for shot in shots if shot.unchanged]
        assert len(still) >= 5
        for shot in still:
            assert shot.toast, shot.name
    # Leaving a country out changes one mark among four: said too, and by name.
    (market,) = [s for s in walk() if s.name == "Страны: исключена одна"]
    assert market.toast == texts.market_toast(users.market("RU"), True) and \
        "Россия" in market.toast


def test_a_toast_is_one_line_and_a_window_a_sentence():
    """A toast is gone in two seconds: one line, no full stop — unless it is
    several sentences. What must be read is a window, and written as text."""
    answers = [shot for shot in walk() + walk_en() if shot.toast]
    assert {shot.alert for shot in answers} == {True, False}
    for shot in answers:
        assert len(shot.toast) <= 200, shot.toast
        several = ". " in shot.toast
        if shot.alert or several:
            assert shot.toast.endswith("."), shot.toast
        else:
            assert not shot.toast.endswith("."), shot.toast


WHEN = re.compile(r" · 🕐 \d\d\.\d\d \d\d:\d\d (МСК|MSK|UTC[+−]\d\d?(:\d\d)?)$")


def test_a_card_reads_the_same_way_whatever_the_post():
    """The title, then the section with the pay, then the niches; one line
    says where and when, with the zone; the first button opens the post, and
    a post only members can open is said to be one."""
    for shots, t in both():
        cards = [shot for shot in shots if shot.kind == CARD]
        assert len(cards) > len(POSTS)
        private = 0
        for shot in cards:
            lines = shot.text.split("\n")
            assert re.fullmatch(r"<b>[^\n]+</b>", lines[0]), (shot.name, lines[0])
            order = lines[1].startswith(t.CARD_SECTIONS["order"])
            assert order or lines[1].startswith(t.CARD_SECTIONS["vacancy"]), \
                (shot.name, lines[1])
            pay = t.PAY_ICONS["order" if order else "vacancy"]
            assert (" · " not in lines[1]) or f" · {pay} " in lines[1], (shot.name, lines[1])
            if order:
                assert f" · {pay} " in lines[1], \
                    "an order always says its budget, or that it has none"
            assert len([line for line in lines if WHEN.search(line)]) == 1, \
                (shot.name, shot.text)
            assert shot.rows == [[t.POST_BUTTON, t.PITCH_BUTTON]] or \
                shot.rows == [[t.POST_BUTTON, t.PITCHED_BUTTON]], shot.rows
            opens = shot.urls[t.POST_BUTTON]
            closed = opens.startswith("https://t.me/c/")
            private += closed
            assert closed == (t.PRIVATE_POST in shot.text), (shot.name, opens)
            named = re.findall(r'<a href="[^"]+">([^<]*)</a>', shot.text)
            assert len(named) <= t.REPOSTS_SHOWN and len(set(named)) == len(named), named
            assert not [name for name in named if name.strip().isdigit() or not name.strip()], \
                (shot.name, "a link is named after its place, never «1» or «2»")
        assert private >= 3
        # Of four copies the button opens the one anybody can.
        (four,) = [s for s in cards if s.name == "an order posted in four places"]
        assert four.urls[t.POST_BUTTON] == "https://reddit.com/r/forhire/9"
        assert t.PRIVATE_CHAT in four.text and t.PRIVATE_POST not in four.text


def test_the_summary_names_each_part_by_its_icon():
    """A line of the summary opens with the icon its button in the menu has,
    so the eye goes from the line to the button that changes it."""
    icons = {label.split()[0] for label in texts.PARTS.values()}
    icons |= {icon for icon, _, _ in texts.SECTIONS.values()}
    icons |= {niche.icon for niche in catalog.CATALOG}
    menus = [shot for shot in _users_own() if shot.text.startswith(texts.MENU_HEAD)]
    assert len(menus) > 5
    several = 0
    for shot in menus:
        body = shot.text.split("\n\n")[1].split("\n")
        if body[0][0].isdigit():
            # Several profiles: a line each, and a button each with its words.
            several += 1
            assert [line.split(". ", 1)[1] for line in body] == \
                [label.split(". ", 1)[1] for label in shot.labels[:len(body)]], shot.name
            continue
        assert len(body) >= 3
        for line in body:
            assert line.split()[0] in icons, (shot.name, line)
        parts = {label.split()[0] for label in shot.labels} & icons
        assert {line.split()[0] for line in body} - {i for i, _, _ in texts.SECTIONS.values()} \
            - {n.icon for n in catalog.CATALOG} <= parts, (shot.name, "a line with no button")
    assert several, "the walk sees a menu of several profiles"


# What the bot never writes, and why.
NEVER = {
    "объявлени": "a post is «заказ», «вакансия» or «карточка»",
    "показыва": "the bot «присылает»",
    "сразу, как": "«как только»",
    "(а)": "no «отписал(а)»: a sentence built so it needs no gender",
    "...": "an ellipsis is «…»",
    " - ": "a dash is «—»",
    '"': "quotes are «»",
}


def _texts_own(module=texts) -> list[str]:
    """Every string texts.py holds or builds with nothing asked — or
    texts_en.py, `module`: the words the walk does not reach are held to the
    same rules."""
    found: list[str] = []

    def take(value) -> None:
        if isinstance(value, str):
            found.append(value)
        elif isinstance(value, dict):
            for item in value.values():
                take(item)
        elif isinstance(value, (tuple, list)):
            for item in value:
                take(item)

    for name, value in vars(module).items():
        if name.startswith("__"):
            continue
        if inspect.isfunction(value) and value.__module__ == module.__name__:
            needs = [p for p in inspect.signature(value).parameters.values()
                     if p.default is p.empty]
            if not needs:
                take(value())
        elif not inspect.ismodule(value) and not inspect.isclass(value):
            take(value)
    return found


def test_the_bot_s_words_follow_one_set_of_rules():
    """One vocabulary and one way to write a number, checked over every
    screen of the walk and every string of texts.py. A card's body is the
    post's own words and is not held to them; its frame is texts.py's."""
    said = [(shot.name, _seen(shot)) for shot in walk() if shot.kind != CARD]
    said += [(shot.name, shot.toast) for shot in walk() if shot.toast]
    said += [(shot.name, label) for shot in walk() for label in shot.labels]
    said += [("texts.py", re.sub(r"<[^>]+>", "", text)) for text in _texts_own()]
    assert len(said) > 400
    for where, text in said:
        for word, why in NEVER.items():
            assert word not in text, (where, word, why, text)
        assert not re.search(r"\d\s+%", text), (where, "«11%», no space", text)
        assert not re.search(r"\d ?\$", text), (where, "«$300», the sign first", text)
        assert not re.search(r"\$\d{4,}", text), (where, "«$1 000», thousands apart", text)
        for share in re.findall(r"(\d+)%", text):
            assert int(share) <= 100, (where, text)
    # What a command of the menu is said to do fits the menu's one line.
    for name, about in texts.COMMANDS:
        assert len(about) <= texts.COMMAND_CHARS and about[0].islower() \
            and not about.endswith("."), (name, about)
    # A refusal names the command that does what was wanted.
    for refusal in (texts.ALREADY_PAUSED, texts.PAUSE_WHEN_STOPPED, texts.ALREADY_ON,
                    texts.STOPPED, texts.ALREADY_STOPPED, texts.STOPPED_NEW,
                    texts.ALREADY_STOPPED_NEW, texts.NOT_SET_UP, texts.DM_ONLY,
                    *(texts.unknown(state, command) for command in (False, True)
                      for state in (texts.ON, texts.PAUSED_STATE, texts.STOPPED_STATE))):
        assert re.search(r"/[a-z]+", refusal), refusal


# What the English never writes, and why: the rules of the Russian that are
# not about Russian words.
NEVER_EN = {
    "...": "an ellipsis is «…»",
    " - ": "a dash is «—»",
    '"': "quotes are “”",
    " ,": "no space before a comma",
}
# A word in Cyrillic.
CYRILLIC = re.compile(r"[А-Яа-яЁё]+")


def _data_words() -> set[str]:
    """The Russian a screen may carry in English all the same: what stage 2
    wrote and the post's own words, the feeds' titles, people's names — and
    the button to Russian, which names it in its own words."""
    found: set[str] = set()

    def take(value) -> None:
        if isinstance(value, str):
            found.update(CYRILLIC.findall(value))
        elif isinstance(value, dict):
            for item in value.values():
                take(item)
        elif isinstance(value, (tuple, list)):
            for item in value:
                take(item)

    take(POSTS)
    take(FEEDS)
    take(["Анна", "Борис", "Вера", "Галина", "Спамер", "Готовый"])
    take(texts_en.LANG_BUTTON)
    return found


def test_the_english_session_says_nothing_in_russian_but_the_posts():
    """Every screen, button, toast, card frame and command answer of the
    English session is in English: a word in Cyrillic is a word of a post —
    what stage 2 wrote in Russian, whoever reads it, or the post itself —
    of a feed's title or of a person's name. So is every string of
    texts_en.py."""
    data = _data_words()
    shots = walk_en()
    assert len(shots) > 100 and {s.kind for s in shots} == {SCREEN, ANSWER, CARD, NEWS, TAP}
    assert len({(s.part, s.name) for s in shots}) == len(shots), "a name a shot"
    said = [(shot.name, _seen(shot)) for shot in shots]
    said += [(shot.name, shot.toast) for shot in shots if shot.toast]
    said += [(shot.name, label) for shot in shots for label in shot.labels]
    for where, text in said:
        # A gist cut short ends in part of a word of the post, and «…».
        cut = set(re.findall(CYRILLIC.pattern + "(?=…)", text))
        for word in CYRILLIC.findall(text):
            assert word in data or word in cut and any(w.startswith(word) for w in data), \
                (where, word, text)
    for text in _texts_own(texts_en):
        assert not CYRILLIC.search(text) or text == texts_en.LANG_BUTTON, text


def test_the_english_follows_the_same_rules():
    """The rules of the Russian that are not about its words: quotes, dashes,
    the ellipsis, money written one way, a command's line in the menu, and a
    refusal that names the command that does what was wanted."""
    said = [(shot.name, _seen(shot)) for shot in walk_en() if shot.kind != CARD]
    said += [(shot.name, shot.toast) for shot in walk_en() if shot.toast]
    said += [(shot.name, label) for shot in walk_en() for label in shot.labels]
    said += [("texts_en.py", re.sub(r"<[^>]+>", "", text)) for text in _texts_own(texts_en)]
    assert len(said) > 400
    for where, text in said:
        for word, why in NEVER_EN.items():
            assert word not in text, (where, word, why, text)
        assert not re.search(r"\d\s+%", text), (where, "«11%», no space", text)
        assert not re.search(r"\d ?\$", text), (where, "«$300», the sign first", text)
        assert not re.search(r"\$\d{4,}", text), (where, "«$1,000», thousands apart", text)
    for name, about in texts_en.COMMANDS:
        assert len(about) <= texts_en.COMMAND_CHARS and about[0].islower() \
            and not about.endswith("."), (name, about)
    t = texts_en
    for refusal in (t.ALREADY_PAUSED, t.PAUSE_WHEN_STOPPED, t.ALREADY_ON, t.STOPPED,
                    t.ALREADY_STOPPED, t.STOPPED_NEW, t.ALREADY_STOPPED_NEW, t.NOT_SET_UP,
                    t.DM_ONLY, *(t.unknown(state, command) for command in (False, True)
                                 for state in (t.ON, t.PAUSED_STATE, t.STOPPED_STATE))):
        assert re.search(r"/[a-z]+", refusal), refusal


def test_the_owner_s_numbers_add_up():
    """The reports of the walk's own week: every new user is either through
    the setup or stopped at a step of it, and a share is said of a base that
    can carry one."""
    reports = {shot.name: shot.text for shot in walk() if shot.kind == OWNER}
    week = reports["/stats 7"]
    done, new, stops = re.search(
        r"Настройка новых: закончили (\d+) из (\d+)(?: · остановились на шаге: (.+))?", week
    ).groups()
    stopped = sum(int(n) for n in re.findall(r" (\d+)(?: ·|$)", stops or ""))
    assert int(new) == int(re.search(r"новых (\d+)", week).group(1))
    assert int(done) + stopped == int(new), (done, stops, new)
    rows = re.findall(r"^(.+?) · (\d+) · (\d+) · (—|\d+%)$", week, re.M)
    assert len(rows) >= 3
    for label, cards, marks, share in rows:
        cards, marks = int(cards), int(marks)
        if share == "—":
            assert cards < bot.MIN_BASE or marks > cards, (label, cards)
        else:
            assert cards >= bot.MIN_BASE and share == f"{round(100 * marks / cards)}%", label
    assert "%" not in reports["/stats когорты"].split("\n")[2], "five people are no base"
    # The people /users lists are the people /user opens, by a tap.
    listed = {int(user_id) for user_id in re.findall(r"/user_(\d+)", reports["/users"])}
    assert listed == {ANNA, BORIS, VERA, GALINA, SPAMMER}, listed
