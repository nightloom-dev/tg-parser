"""Everything the bot says to its users, in one place, so that it can be read
and reworded together: the greeting, every setup and settings screen and its
buttons, the summary, the answers to /pause, /resume and /stop, the refusal a
banned user gets, the invitation the old feed's subscribers get, the words on
a card and its buttons, the answers to «Отписал», /help and the command menu.

Russian, short, on «ты», one question per screen. Niches and countries are
named from their catalogs (core/niches.py, core/users.py), never here: a niche
added there shows up on every screen without a line changing in this file.
The admins' texts — /status, /stats, the alerts, the lines only an admin's
card carries — stay with the code that draws them in telegram.py.
"""

from ..core import niches as catalog
from ..core import users

# --- the sections, as every screen names them --------------------------------

# section key (facts.SECTIONS) -> (icon, name, what it is). The vacancy's icon
# is the one its card opens with.
SECTIONS = {
    "order": ("📝", "Заказы", "разовая работа: проект, задача, почасовая оплата"),
    "vacancy": ("💼", "Вакансии", "работа в штат"),
}


def _niche_list() -> str:
    """«💻 разработка, 🎨 дизайн, 🎬 видео», from the catalog."""
    return ", ".join(f"{n.icon} {n.label.lower()}" for n in catalog.CATALOG)


def _ul(items: list[str]) -> str:
    return "<ul>" + "".join(f"<li>{item}</li>" for item in items) + "</ul>"


# --- buttons -----------------------------------------------------------------

START = "🚀 Настроить ленту"
BACK = "← Назад"
NEXT = "Дальше →"
DONE = "✅ Готово"
CHANGE = "✏️ Изменить"
SETTINGS = "⚙️ Настройки"
PAUSE = "⏸ Пауза"
RESUME = "▶️ Включить ленту"
# What is chosen, and what is left out.
CHOSEN = "✅"
LEFT_OUT = "🚫"
ALL_SUBS = "Все направления"
NO_BUDGET_SHOWN = "✅ Заказы без бюджета — показывать"
NO_BUDGET_HIDDEN = "🚫 Заказы без бюджета — не показывать"
# The parts of /settings, each changed on its own.
PARTS = {"sec": "🗂 Разделы", "nic": "🧩 Ниши", "bud": "💰 Бюджет", "mkt": "🌍 Страны"}


def section_button(key: str, chosen: bool) -> str:
    """«📝 Заказы», and «✅ Заказы» once chosen: the mark takes the icon's place."""
    icon, name, _ = SECTIONS[key]
    return f"{CHOSEN if chosen else icon} {name}"


def niche_button(niche: catalog.Niche, chosen: bool) -> str:
    return f"{CHOSEN if chosen else niche.icon} {niche.label}"


def checked(label: str, chosen: bool) -> str:
    """A sub-niche, a budget: «✅» in front once chosen."""
    return f"{CHOSEN} {label}" if chosen else label


def budget_button(amount: int) -> str:
    return f"от ${amount:,}".replace(",", " ") if amount else "Любой"


def market_button(m: users.Market, left_out: bool) -> str:
    return f"{LEFT_OUT if left_out else m.flag} {m.label}, {m.sign}"


# --- the screens -------------------------------------------------------------

def greeting() -> str:
    return (
        "👋 <b>Привет! Я присылаю свежие заказы и вакансии для фрилансеров.</b>\n\n"
        "Ищу их в Telegram-чатах, на Reddit, Hacker News и в рассылках бирж, "
        "отсеиваю рекламу и спам — и присылаю сюда, пока они свежие.\n\n"
        f"Ниши: {_niche_list()}.\n"
        "Это бесплатно, а настройка займёт минуту."
    )


def step(n: int, total: int, title: str) -> str:
    """A setup screen's heading: where in the setup it is, and its question."""
    return f"<b>Шаг {n} из {total} · {title}</b>"


def part(title: str) -> str:
    """The same screen opened from /settings: no steps, the change is one."""
    return f"<b>{title}</b>"


TITLES = {
    "sec": "Что присылать?",
    "nic": "Какие ниши?",
    "bud": "Минимальный бюджет заказа",
    "mkt": "Кого не показывать?",
}


def sections_body() -> str:
    lines = [f"{icon} <b>{name}</b> — {about}." for icon, name, about in SECTIONS.values()]
    return "\n".join(lines) + "\n\nМожно выбрать оба."


NICHES_BODY = "Можно несколько. Направления внутри ниши уточним дальше."


def sub_title(niche: catalog.Niche, n: int, of: int) -> str:
    """«💻 Разработка», and «(1 из 2)» when more than one niche is chosen."""
    return f"{niche.icon} {niche.label}" + (f" ({n} из {of})" if of > 1 else "")


SUBS_BODY = ("Какие направления? Отметь нужные — или оставь «Все направления», "
             "и придёт всё по этой нише.")

BUDGET_BODY = ("Заказы с меньшим бюджетом не придут. Рубли, евро и другие валюты "
               "пересчитываю в доллары.\nНа вакансии это не влияет.")

MARKETS_BODY = "Отметь страну — и не придут ни заказы оттуда, ни оплата в её валюте."
MARKETS_NONE = "Подходят все — просто жми «Дальше»."

# Under a screen opened from /settings, where there is no «Дальше» to press.
SAVED_AT_ONCE = "<i>Изменения сохраняются сразу.</i>"

SUMMARY_HEAD = "<b>Почти готово! Проверь:</b>"
SUMMARY_ASK = "Всё верно? Жми «Готово» — и я начну присылать подходящее."

CHANGE_HEAD = "<b>Что поменять?</b>"

DONE_TEXT = (
    "🎉 <b>Готово, лента включена!</b>\n\n"
    "Как появится подходящий заказ или вакансия — пришлю сюда.\n\n"
    "/settings — поменять настройки\n"
    "/pause — поставить на паузу\n"
    "/help — справка"
)

MENU_HEAD = "<b>⚙️ Настройки</b>"
MENU_ASK = "Что поменять?"
STATUS_ON = "▶️ Лента включена"
STATUS_PAUSED = "⏸ Лента на паузе"
STATUS_STOPPED = "⏹ Лента остановлена"


# --- the summary: what a user has chosen, a line a part ----------------------

def _sections_line(s: users.Settings) -> str:
    if s.sections == ["order", "vacancy"]:
        return "📝 Заказы и 💼 вакансии"
    if s.sections == ["order"]:
        return "📝 Только заказы"
    if s.sections == ["vacancy"]:
        return "💼 Только вакансии"
    return "🗂 Разделы не выбраны"


def _niche_lines(s: users.Settings) -> list[str]:
    lines = []
    for niche in s.chosen():
        subs = s.subs(niche.key)
        named = ("все направления" if subs == users.ALL
                 else ", ".join(catalog.label(niche.key, sub) for sub in subs or ()))
        lines.append(f"{niche.icon} {niche.label}: {named}")
    return lines or ["🧩 Ниши не выбраны"]


def _budget_line(s: users.Settings) -> str:
    if not s.min_budget_usd:
        return ("💰 Любой бюджет, и без бюджета тоже" if s.show_no_budget
                else "💰 Любой бюджет, но только указанный")
    amount = budget_button(s.min_budget_usd).removeprefix("от ")
    return (f"💰 Бюджет от {amount} или не указан" if s.show_no_budget
            else f"💰 Бюджет от {amount}")


def _markets_line(s: users.Settings) -> str:
    out = [f"{m.label} ({m.sign})" for m in users.MARKETS if s.leaves_out(m)]
    if not out:
        return "🌍 Страны и валюты: все"
    return f"{LEFT_OUT} Не показывать: {', '.join(out)}"


def summary(s: users.Settings, budget: bool, markets: bool) -> str:
    """The user's settings, a line each: sections, every niche, the budget
    (when orders are on and the plan has it) and the countries left out."""
    lines = [_sections_line(s), *_niche_lines(s)]
    if budget:
        lines.append(_budget_line(s))
    if markets:
        lines.append(_markets_line(s))
    return "\n".join(lines)


# --- answers to a tap, shown for a moment on top of the chat ------------------

NEED_SECTION = "Выбери хотя бы один раздел"
NEED_NICHE = "Выбери хотя бы одну нишу"
NICHE_GONE = "Эта ниша уже не выбрана"
TOO_MANY_NICHES = "Больше ниш не выбрать"
PAUSED_TOAST = "Лента на паузе"
RESUMED_TOAST = "Лента снова включена"
STALE = "Эта кнопка больше не работает."


# --- answers to the commands -------------------------------------------------

PAUSED = "⏸ Лента на паузе: карточки не приходят, настройки сохранены.\nВключить снова — /resume."
ALREADY_PAUSED = "Лента и так на паузе. Включить — /resume."
RESUMED = "▶️ Лента снова включена — присылаю подходящие заказы и вакансии."
ALREADY_ON = "Лента и так включена. Поменять настройки — /settings."
STOPPED = ("⏹ Готово, больше ничего не присылаю. Настройки сохранены — "
           "чтобы вернуться, нажми /start.")
ALREADY_STOPPED = "Я и так ничего не присылаю. Чтобы начать — /start."
NOT_SET_UP = "Лента ещё не настроена — это займёт минуту: /start."
WELCOME_BACK = "👋 <b>С возвращением!</b>"
DM_ONLY = "Это работает в личке — напиши мне туда /start. /help — справка."
OLD_TEXT_LINK = ("Эта ссылка больше не работает: исходный текст заказа бот больше "
                 "не присылает. Открой пост кнопкой «🔗 Пост» на карточке.")
BANNED = "Доступ к боту закрыт."


def invitation() -> str:
    """The one message a subscriber of the old feed gets: the feed they had
    is off, and setting up the new one is a minute."""
    return (
        "👋 <b>Бот обновился!</b>\n\n"
        "Теперь он присылает заказы и вакансии под твои ниши — "
        f"{_niche_list()} — с фильтром по бюджету и странам. "
        "Старая общая лента выключена.\n\n"
        "Настрой свою — это минута и бесплатно."
    )


# --- the card ----------------------------------------------------------------

# Under the title, before the niche: which section the post is in.
CARD_SECTIONS = {"order": "📝 Заказ", "vacancy": "💼 Вакансия"}
# An order that names no budget says so; a vacancy with no salary says nothing.
NO_BUDGET = "💰 Бюджет не указан"
# A vacancy's format.
WORK_FORMATS = {"remote": "🏠 удалённо", "office": "🏢 офис", "hybrid": "🏢 гибрид"}
# Under a card whose post is only a title (a LinkedIn alert's listing): the
# rest is behind the link, not in the letter.
TITLE_ONLY_ORDER = "📭 <i>В письме только название — что нужно сделать, смотри по кнопке «Пост»</i>"
TITLE_ONLY_VACANCY = ("📭 <i>В письме только должность, компания и место — "
                      "подробности по кнопке «Пост»</i>")
# Over the post's own words, folded at the bottom of the card.
ORIGINAL = "📄 <i>Текст поста:</i>"


def reposts(more: int, links_html: list[str]) -> str:
    """The copies of the post in `more` other chats, by number: «🔁 Ещё в 2
    чатах: 1 · 2 · 3», and past the links shown, how many are not: «+40»."""
    rest = more + 1 - len(links_html)
    return (f"🔁 Ещё в {more} {_chats(more)}: " + " · ".join(links_html)
            + (f" +{rest}" if rest > 0 else ""))


def _chats(n: int) -> str:
    return plural(n, "чате", "чатах", "чатах")


POST_BUTTON = "🔗 Пост"
PITCH_BUTTON = "📨 Отписал"
PITCHED_BUTTON = "✅ Отписал"

PITCH_ON = "Отмечено: ты написал(а) клиенту. Нажал(а) по ошибке — нажми ещё раз."
PITCH_OFF = "Отметка снята."
PITCH_ALREADY_ON = "Уже отмечено — карточка обновлена."
PITCH_ALREADY_OFF = "Отметки уже нет — карточка обновлена."


def order_gone(days: int) -> str:
    return f"Заказ не найден — в базе они живут {days} дн."


# --- after setup -------------------------------------------------------------

# How many of the last day's posts a user who has just set up is sent, and
# how far back they are looked for.
SAMPLE_SIZE = 5
SAMPLE_HOURS = 24


def sample_head(n: int) -> str:
    """The one line above the posts a user who has just set up is sent."""
    return (f"🗂 Для начала — {n} {plural(n, 'пост', 'поста', 'постов')} за последние сутки "
            "под твои настройки. Новые будут приходить сюда сами.")


SAMPLE_NONE = ("🗂 За последние сутки под твои настройки ничего не нашлось. Новые заказы "
               "и вакансии будут приходить сюда сами, как только появятся.")


# --- /me ---------------------------------------------------------------------

# The ranges /me shows, in days, today included.
ME_DAYS = (7, 30)


def me_html(spans: list[tuple[int, dict[str, int]]], paused: bool = False) -> str:
    """/me: for each (days, numbers) — store.user_numbers over those days —
    the cards that came, by section and by niche, and how many times
    «Отписал» was pressed. A line each, the counts first: read at a glance.
    HTML."""
    lines = ["📊 <b>Твоя лента</b>"]
    if paused:
        lines.append("⏸ Сейчас на паузе — карточки не приходят. Включить: /resume")
    if not any(numbers.get("cards") for _, numbers in spans):
        lines += ["", "Карточек пока не было: они приходят, как только появляется "
                      "заказ или вакансия под твои настройки. Поменять их — /settings."]
        return "\n".join(lines)
    for days, numbers in spans:
        cards, pitched = numbers.get("cards", 0), numbers.get("pitched", 0)
        lines += ["", f"<b>За {days} {plural(days, 'день', 'дня', 'дней')}:</b> "
                      f"{cards} {plural(cards, 'карточка', 'карточки', 'карточек')}"
                      f" · 📨 отписал {pitched} {plural(pitched, 'раз', 'раза', 'раз')}"]
        if not cards:
            continue
        sections = [f"{icon} {name} {numbers[f'cards:{key}']}"
                    for key, (icon, name, _) in SECTIONS.items() if numbers.get(f"cards:{key}")]
        lines.append(" · ".join(sections))
        found = [f"{n.icon} {n.label} {numbers[f'cards:niche:{n.key}']}"
                 for n in catalog.CATALOG if numbers.get(f"cards:niche:{n.key}")]
        if found:
            lines.append(" · ".join(found))
    return "\n".join(lines)


def plural(n: int, one: str, few: str, many: str) -> str:
    """The Russian form for `n`: 1 карточка, 2 карточки, 5 карточек."""
    n = abs(n)
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


# --- the command menu and /help ----------------------------------------------

# What a user sees in Telegram's menu, and in /help, in this order.
COMMANDS = (
    ("start", "настроить ленту"),
    ("settings", "разделы, ниши, бюджет, страны"),
    ("me", "сколько пришло карточек и сколько раз отписал"),
    ("pause", "поставить ленту на паузу"),
    ("resume", "снова присылать"),
    ("help", "что умеет бот"),
    ("stop", "остановить бота"),
)
# The one command a group sees in its menu.
GROUP_COMMAND = ("help", "что умеет бот")


def help_html(commands: list[str]) -> str:
    """/help for everyone, rich HTML: what the bot does, the two sections, the
    buttons on a card, the commands (`commands`, written out by the caller)."""
    return (
        "<h3>🤖 Что умеет бот</h3>"
        f"<p>Присылаю свежие заказы и вакансии для фрилансеров: {_niche_list()}. "
        "Ищу их в Telegram-чатах, на Reddit, Hacker News и в рассылках бирж и "
        "отсеиваю рекламу, резюме, спам и работу без оплаты.</p>"
        "<h4>Два раздела</h4>"
        + _ul([f"<b>{icon} {name}</b> — {about}" for icon, name, about in SECTIONS.values()])
        + "<p>Разделы, ниши, минимальный бюджет и страны, которые не нужны, "
        "выбираешь ты — в /settings.</p>"
        "<h4>Кнопки под карточкой</h4>"
        + _ul([
            "<b>🔗 Пост</b> — открыть заказ там, где его нашли",
            ("<b>📨 Отписал</b> — отметить, что написал(а) клиенту: видно только тебе, "
             "нажми ещё раз, чтобы снять отметку"),
        ])
        + "<h4>Команды</h4>" + _ul(commands)
        + "<p>Бот бесплатный.</p>"
    )
