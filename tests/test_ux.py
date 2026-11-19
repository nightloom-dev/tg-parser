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
import tempfile
import time
from dataclasses import dataclass, field

from src.tgparser.core import store, users
from src.tgparser.delivery import texts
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
    row, which of them open a link, and the answer the tap got."""

    part: str
    name: str
    how: str
    kind: str
    text: str
    rows: list[list[str]] = field(default_factory=list)
    links: set[str] = field(default_factory=set)
    toast: str | None = None


# The feeds the walk's posts came from, as the cards name them.
FEEDS = {"reddit:forhire": "r/forhire", "telegram:-100555": "Фриланс | Заказы",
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
        dict(ORDER, title="Логотип для кофейни", niches={"design": ["branding"]}, budget=None,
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


class _Walk:
    """The session being recorded: the shots so far and the part they are in."""

    def __init__(self) -> None:
        self.shots: list[Shot] = []
        self.part = ""

    def add(self, name: str, how: str, kind: str, text: str, markup=None,
            toast: str | None = None) -> None:
        rows = markup.inline_keyboard if markup else []
        self.shots.append(Shot(
            self.part, name, how, kind, text, [[b.text for b in row] for row in rows],
            {b.text for row in rows for b in row if b.url}, toast))

    def screen(self, phone: Phone, name: str, how: str, toast: str | None = None) -> None:
        """The screen the phone is on now."""
        self.add(name, how, SCREEN, *phone.screens[phone.last], toast)

    def tap(self, phone: Phone, label: str, name: str, how: str = "") -> None:
        toast = phone.tap(label)
        self.screen(phone, name, how or f"тап «{label}»", toast)

    def say(self, phone: Phone, text: str, name: str, how: str = "") -> None:
        """What the bot answered to a message, a shot each."""
        before = set(phone.screens)
        got = phone.send(text)
        new = [phone.screens[i] for i in phone.screens if i not in before]
        for i, answer in enumerate(got):
            markup = next((m for t, m in new if t == answer), None)
            self.add(name + (f" ({i + 1})" if len(got) > 1 else ""), how or f"пишет «{text}»",
                     SCREEN if markup else ANSWER, answer, markup)
        if not got:
            self.add(name, how or f"пишет «{text}»", ANSWER, "")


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


def _first_run(w: _Walk) -> Phone:
    w.part = "A. Первый запуск: оба раздела, две ниши, каждый фильтр"
    a = Phone(ANNA, "Анна")
    w.say(a, "/start", "Приветствие")
    w.tap(a, texts.START, "Разделы: ничего не выбрано")
    w.tap(a, texts.NEXT, "Разделы: «Дальше» без выбора")
    w.tap(a, texts.section_button("order", False), "Разделы: выбран один")
    w.tap(a, texts.section_button("vacancy", False), "Разделы: выбраны оба")
    w.tap(a, texts.NEXT, "Ниши: ничего не выбрано")
    w.tap(a, texts.NEXT, "Ниши: «Дальше» без выбора")
    first, second = a.labels()[:2]
    a.tap(first)
    w.tap(a, second, "Ниши: выбраны две", f"тап «{first}», затем «{second}»")
    w.tap(a, texts.NEXT, "Направления первой ниши: все")
    one = next(x for x in a.labels() if x not in (texts.BACK, texts.NEXT)
               and texts.ALL_SUBS not in x)
    w.tap(a, one, "Направления: отмечено одно")
    w.tap(a, texts.NEXT, "Направления второй ниши")
    w.tap(a, texts.NEXT, "Бюджет: как есть")
    w.tap(a, texts.budget_button(300), "Бюджет: выбран порог")
    w.tap(a, texts.NO_BUDGET_HIDE, "Бюджет: без «не указан»")
    w.tap(a, texts.NEXT, "Зарплата: как есть")
    w.tap(a, texts.salary_button(2000), "Зарплата: выбран порог")
    w.tap(a, texts.NEXT, "Формат работы: любой")
    w.tap(a, texts.format_button("office", True), "Формат: офис убран")
    a.tap(texts.format_button("hybrid", True))
    w.tap(a, texts.format_button("remote", True), "Формат: последний убрать нельзя",
          "убрал и гибрид, затем тап по последнему оставшемуся")
    a.tap(texts.format_button("hybrid", False))
    w.tap(a, texts.NEXT, "Страны: никто не исключён")
    russia = users.market("RU")
    w.tap(a, texts.market_button(russia, False), "Страны: исключена одна")
    w.tap(a, texts.NEXT, "Сводка")
    w.tap(a, texts.CHANGE, "Сводка → «Изменить»")
    a.tap(texts.BACK)
    w.tap(a, texts.DONE, "Настройка закончена", f"«{texts.BACK}» к сводке, затем «{texts.DONE}»")
    first = [(text, markup) for chat, text, markup in flush() if chat == ANNA]
    for i, (text, markup) in enumerate(first, start=1):
        w.add(f"Сразу после настройки ({i} из {len(first)})", "приходит само",
              CARD if markup else NEWS, text, _markup(markup))
    return a


def _markup(raw):
    """The outbox hands a keyboard over as it stored it; a shot reads one."""
    from aiogram.types import InlineKeyboardMarkup
    if raw is None or isinstance(raw, InlineKeyboardMarkup):
        return raw
    return InlineKeyboardMarkup.model_validate(raw)


def _shortest(w: _Walk) -> None:
    w.part = "B. Первый запуск: кратчайший путь"
    b = Phone(BORIS, "Борис")
    b.send("/start")
    taps = 0
    for label in (texts.START, texts.section_button("order", False), texts.NEXT):
        b.tap(label)
        taps += 1
    b.tap(b.labels()[0])
    w.tap(b, texts.NEXT, "Направления единственной ниши", "…раздел «Заказы», первая ниша")
    w.tap(b, texts.NEXT, "Бюджет, когда вакансии выключены")
    w.tap(b, texts.NEXT, "Страны")
    w.tap(b, texts.NEXT, "Сводка")
    taps += 5
    with patched(store, "orders_since", lambda at: []):
        toast = b.tap(texts.DONE)
        taps += 1
        w.screen(b, "Готово", f"«{texts.DONE}»: {taps} нажатий от /start", toast)
        for chat, text, markup in flush():
            if chat == BORIS:
                w.add("Сразу после настройки: за сутки ничего", "приходит само", NEWS, text)
    w.taps = taps


def _odd_turns(w: _Walk) -> None:
    w.part = "C. Настройка: странные пути"
    c = Phone(VERA, "Вера")
    w.say(c, "привет, как дела?", "Текст от того, кто ещё не настроил ленту")
    for command in ("/me", "/pause", "/resume", "/settings", "/stop", "/start"):
        w.say(c, command, f"{command} до настройки")
    c.tap(texts.START)
    c.tap(texts.section_button("vacancy", False))
    c.tap(texts.NEXT)
    c.tap(c.labels()[2])
    w.tap(c, texts.NEXT, "Только вакансии: направления", "…раздел «Вакансии», третья ниша")
    w.tap(c, texts.NEXT, "Только вакансии: зарплата, без шага бюджета")
    w.tap(c, texts.NO_BUDGET_HIDE, "Зарплата: без «не указана»")
    c.tap(texts.BACK)
    w.tap(c, texts.BACK, "Назад из середины", f"два раза «{texts.BACK}»")
    w.screen(c, "Кнопка, которой бот не понимает", "тап по кнопке старой версии",
             c.press("u:w:bud:99999"))
    w.say(c, "/start", "/start посреди настройки")


def _settings(w: _Walk, a: Phone) -> None:
    w.part = "D. Настройки после настройки"
    w.say(a, "/settings", "Меню")
    w.tap(a, texts.PARTS["sec"], "Разделы")
    w.tap(a, texts.section_button("vacancy", True), "Разделы: вакансии выключены")
    w.tap(a, texts.section_button("order", True), "Разделы: последний выключить нельзя")
    w.tap(a, texts.PART_DONE, "Меню без вакансий")
    a.tap(texts.PARTS["sec"])
    a.tap(texts.section_button("vacancy", False))
    a.tap(texts.PART_DONE)
    w.tap(a, texts.PARTS["nic"], "Ниши")
    w.tap(a, texts.NEXT, "Ниши → направления")
    w.tap(a, texts.NEXT, "Последний экран части")
    a.tap(texts.PART_DONE)
    for key in ("bud", "sal", "fmt", "mkt"):
        w.tap(a, texts.PARTS[key], f"Часть: {texts.PARTS[key]}")
        toast = a.tap(texts.PART_DONE)
    w.screen(a, "Меню после частей", f"«{texts.PART_DONE}»", toast)
    w.tap(a, texts.PAUSE, "Пауза кнопкой")
    w.tap(a, texts.STATS, "Статистика: на паузе и пока пусто")
    a.tap(texts.SETTINGS)
    w.tap(a, texts.RESUME, "Лента включена кнопкой", f"«{texts.SETTINGS}», затем «{texts.RESUME}»")
    greeting = min(a.screens)
    toast = a.press("u:w:go:sec", greeting)
    w.add("Тап по старому приветствию", f"вверх по чату и «{texts.START}»", SCREEN,
          *a.screens[greeting], toast)
    w.screen(a, "Кнопка раздела, которого нет", "тап по кнопке старой версии",
             a.press("u:e:sec:crypto:1"))


def _commands(w: _Walk, a: Phone) -> None:
    w.part = "E. Команды"
    for command in ("/pause", "/pause", "/me", "/resume", "/resume", "/stop", "/stop",
                    "/settings", "/start"):
        again = " ещё раз" if w.shots[-1].name == command else ""
        w.say(a, command, command + again)
    a.send("/pause")
    a.send("/stop")
    w.say(a, "/start", "/start после /stop, а до него была пауза")
    a.send("/resume")
    w.say(a, "/start", "/start у настроенного")
    w.say(a, "а где мои заказы?", "Текст от настроенного")
    w.say(a, "/orders", "Команда, которой нет")
    w.say(a, "/help", "/help")
    group = Phone(ANNA, "Анна", chat_type="group")
    w.say(group, "/start", "/start в группе")
    w.say(group, "/settings", "/settings в группе")
    banned = Phone(SPAMMER, "Спамер")
    banned.send("/start")
    store.ban(SPAMMER)
    w.say(banned, "/start", "Команда от забаненного")
    w.say(banned, "почему?", "Текст от забаненного")
    w.add("Приглашение подписчикам старой ленты", "приходит само, один раз", NEWS,
          texts.invitation())
    w.shots[-1].rows = [[texts.START]]
    w.add("Меню команд Telegram", "кнопка «/» у поля ввода", ANSWER,
          "\n".join(f"/{name} — {about}" for name, about in texts.COMMANDS))


def _cards(w: _Walk) -> Phone:
    w.part = "F. Карточки"
    set_up(GALINA)
    g = Phone(GALINA, "Галина")
    ids = {}
    for name, (payload, text, links) in POSTS.items():
        ids[name], payload = _stored(payload, text, links, hours=0.1)
        asyncio.run(bot.deliver(ids[name], payload, links))
        for chat, card, markup in flush():
            if chat == GALINA:
                w.add(name, "приходит сама", CARD, card, _markup(markup))
    order_id = ids["an order with a budget"]
    message_id = store.conn().execute(
        "SELECT message_id FROM deliveries WHERE order_id = ? AND chat_id = ?",
        (order_id, GALINA)).fetchone()[0]
    drawn = []

    async def edit(chat_id, message_id, text, markup):
        drawn.append((text, markup))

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
                w.add(name, "тап под карточкой", CARD, *drawn[-1], toast)
            else:
                w.add(name, "тап под карточкой", TAP, "", toast=toast)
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
                 "pitched:order": n // 6}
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
    w.tap(g, texts.SETTINGS, "Из статистики в настройки")


def _owner(w: _Walk) -> None:
    w.part = "H. Что видит владелец"
    admin = Msg(user_id=OWNER_ID, chat_id=OWNER_ID)
    calls = (("/stats 7", bot.cmd_stats, "7"), ("/stats когорты", bot.cmd_stats, "когорты"),
             ("/users", bot.cmd_users, ""), ("/users тихие", bot.cmd_users, "тихие"),
             ("/users топ", bot.cmd_users, "топ"), ("/users чтото", bot.cmd_users, "чтото"),
             (f"/user {GALINA}", bot.cmd_user, str(GALINA)),
             (f"/user {VERA}", bot.cmd_user, str(VERA)))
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


_shots: list[Shot] | None = None
_taps = 0


def walk() -> list[Shot]:
    """Every shot of the session, taken once a run: in a database of its own,
    so that what the walk leaves behind is nobody else's to trip over."""
    global _shots, _taps
    if _shots is None:
        w = _Walk()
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
            _owner(w)
        _shots, _taps = w.shots, w.taps
    return _shots


def _of(*kinds: str) -> list[Shot]:
    return [shot for shot in walk() if shot.kind in kinds]


# --- the bar -----------------------------------------------------------------

def test_the_walk_sees_every_kind_of_screen():
    shots = walk()
    assert len(shots) > 90 and {s.kind for s in shots} == {SCREEN, ANSWER, CARD, NEWS, TAP, OWNER}
    assert len({(s.part, s.name) for s in shots}) == len(shots), "a name a shot"
    cards = [s for s in _of(CARD) if s.part.startswith("F.")]
    assert len(cards) >= len(POSTS), "every post of the walk came as a card"


def test_every_message_is_one_telegram_takes():
    """Balanced HTML within the limit: Telegram refuses the whole message over
    one tag left open, and the person sees nothing at all."""
    for shot in walk():
        if shot.kind == OWNER or shot.text.startswith("<h3>"):
            continue  # rich messages, checked where they are built
        assert balanced(shot.text), (shot.name, shot.text)
        assert bot._units(shot.text) <= 4096, shot.name
