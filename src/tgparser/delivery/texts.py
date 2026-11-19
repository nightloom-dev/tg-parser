"""Everything the bot says to its users, in one place, so that it can be read
and reworded together: the greeting, every setup and settings screen and its
buttons, the summary, the answers to /pause, /resume and /stop, the refusal a
banned user gets, the invitation the old feed's subscribers get, the words on
a card and its buttons, the answers to «Отписал», /help and the command menu.
And the owner's view of the users — /users, /user, /ban, /unban, /plan,
/broadcast — since it names users, their settings and their numbers in the
very words of the screens above.

Russian, short, on «ты», one question per screen. Niches and countries are
named from their catalogs (core/niches.py, core/users.py), never here: a niche
added there shows up on every screen without a line changing in this file.
The rest of the admins' texts — /status, /stats, the alerts, the lines only
an admin's card carries — stay with the code that draws them in telegram.py.
"""

import html
from datetime import datetime

from ..core import config, facts, users
from ..core import niches as catalog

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
# What a card is opened for, named as the button reads wherever it is named.
POST_BUTTON = "🔗 Открыть пост"
BACK = "← Назад"
NEXT = "Дальше →"
DONE = "✅ Готово"
# «Готово» under a part of /settings: plain, since «✅» on these screens marks
# what is chosen, and «✅ Готово» under «✅ Все направления» read as a choice.
PART_DONE = "Готово"
CHANGE = "✏️ Изменить"
SETTINGS = "⚙️ Настройки"
# The user's own numbers (/me), from the menu of /settings.
STATS = "📊 Статистика"
PAUSE = "⏸ Пауза"
RESUME = "▶️ Включить ленту"
# What is chosen, and what is left out.
CHOSEN = "✅"
LEFT_OUT = "🚫"
ALL_SUBS = "Все направления"
# The answer to BUDGET_BODY's last question and to SALARY_BODY's, the chosen
# one marked «✅».
NO_BUDGET_SHOW = "Показывать"
NO_BUDGET_HIDE = "Не показывать"
# The parts of /settings, each changed on its own, in the menu's order.
PARTS = {"sec": "🗂 Разделы", "nic": "🧩 Ниши", "bud": "💰 Бюджет", "sal": "💵 Зарплата",
         "fmt": "🏠 Формат работы", "mkt": "🌍 Страны"}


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


def salary_button(amount: int) -> str:
    return f"от ${amount:,}".replace(",", " ") if amount else "Любая"


def format_name(key: str) -> tuple[str, str]:
    """A work format's icon and its name, as a card writes them
    (WORK_FORMATS): «🏠», «удалённо»."""
    icon, _, name = WORK_FORMATS[key].partition(" ")
    return icon, name


def format_button(key: str, wanted: bool) -> str:
    """«✅ Удалённо», and «🏠 Удалённо» once left out: as a section's."""
    icon, name = format_name(key)
    return f"{CHOSEN if wanted else icon} {name.capitalize()}"


def market_button(m: users.Market, left_out: bool) -> str:
    return f"{LEFT_OUT if left_out else m.flag} {m.label}, {m.sign}"


# --- the screens -------------------------------------------------------------

# Where the posts come from, as the greeting and /help say it: LinkedIn and
# the forums by their alert letters, never by reading the sites themselves.
READS = "Telegram-чаты, Reddit, Hacker News, LinkedIn и профильные форумы"


def greeting() -> str:
    return (
        "👋 <b>Привет! Я присылаю заказы и вакансии для фрилансеров — сразу, "
        "как они появляются.</b>\n\n"
        f"Читаю {READS}, отсеиваю рекламу, резюме и спам.\n\n"
        f"Ниши: {_niche_list()}.\n"
        "Это бесплатно. Настройка займёт минуту — и сразу покажу, что нашлось "
        "за последние сутки."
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
    "bud": "От какого бюджета?",
    "sal": "От какой зарплаты?",
    "fmt": "Какой формат работы?",
    "mkt": "Какие страны исключить?",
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
               "пересчитываю в доллары.\n\n"
               "А заказы, где бюджет не указан?")

# A LinkedIn listing is a title, a company and a place, so whoever hides
# vacancies with no salary hides nearly all of them: said before they choose.
SALARY_BODY = ("Вакансии с зарплатой ниже не придут. Считаю в долларах за месяц: "
               "ставку за час или за год и другие валюты пересчитываю.\n\n"
               "А вакансии, где зарплата не указана? Из LinkedIn почти все такие.")

FORMATS_BODY = ("Отметь, что подходит. Вакансии, где формат не указан, "
                "придут в любом случае.")

MARKETS_BODY = ("Отметь страну — и я не буду присылать заказы и вакансии оттуда "
                "и с оплатой в её валюте.")
# Named as the button is, so the two never drift apart.
MARKETS_NONE = f"Исключать никого не нужно — жми «{NEXT}»."

SUMMARY_HEAD = "<b>Почти готово! Проверь:</b>"
SUMMARY_ASK = "Всё верно? Жми «Готово» — и я начну присылать подходящее."

CHANGE_HEAD = "<b>Что поменять?</b>"

DONE_TEXT = (
    "🎉 <b>Готово, лента включена!</b>\n\n"
    "Как появится подходящий заказ или вакансия — пришлю сюда.\n\n"
    "/settings — поменять настройки\n"
    "/me — твоя статистика\n"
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
        return ("💰 Бюджет любой, в том числе не указанный" if s.show_no_budget
                else "💰 Бюджет любой, но только если указан")
    amount = budget_button(s.min_budget_usd).removeprefix("от ")
    return (f"💰 Бюджет от {amount} или не указан" if s.show_no_budget
            else f"💰 Бюджет от {amount}")


def _salary_line(s: users.Settings) -> str:
    if not s.min_salary_usd:
        return ("💵 Зарплата любая, в том числе не указанная" if s.show_no_salary
                else "💵 Зарплата любая, но только если указана")
    amount = salary_button(s.min_salary_usd).removeprefix("от ")
    return (f"💵 Зарплата от {amount} или не указана" if s.show_no_salary
            else f"💵 Зарплата от {amount}")


def _formats_line(s: users.Settings) -> str:
    wanted = [format_name(f)[1] for f in facts.WORK_FORMATS if f not in s.exclude_formats]
    if len(wanted) == len(facts.WORK_FORMATS):
        return "🏠 Формат работы: любой"
    return f"🏠 Формат работы: {', '.join(wanted)}"


def _markets_line(s: users.Settings) -> str:
    out = [f"{m.label} ({m.sign})" for m in users.MARKETS if s.leaves_out(m)]
    if not out:
        return "🌍 Страны и валюты: все"
    return f"{LEFT_OUT} Не показывать: {', '.join(out)}"


def summary(s: users.Settings, budget: bool, vacancy: bool, markets: bool) -> str:
    """The user's settings, a line each: sections, every niche, the budget
    (when orders are on and the plan has it), the salary and the work format
    (when vacancies are) and the countries left out."""
    lines = [_sections_line(s), *_niche_lines(s)]
    if budget:
        lines.append(_budget_line(s))
    if vacancy:
        lines += [_salary_line(s), _formats_line(s)]
    if markets:
        lines.append(_markets_line(s))
    return "\n".join(lines)


def user_summary(user: users.User) -> str:
    """A user's settings as their own summary shows them: the budget only
    with orders on, the salary and the format only with vacancies on, and
    none of the filters unless their plan has them."""
    filters, sections = user.allows.filters, user.settings.sections
    return summary(user.settings, filters and "order" in sections,
                   filters and "vacancy" in sections, filters)


# --- answers to a tap, shown for a moment on top of the chat ------------------

NEED_SECTION = "Выбери хотя бы один раздел"
NEED_NICHE = "Выбери хотя бы одну нишу"
NEED_FORMAT = "Оставь хотя бы один формат"
NICHE_GONE = "Эта ниша уже не выбрана"
TOO_MANY_NICHES = "Больше ниш не выбрать"
PAUSED_TOAST = "Лента на паузе"
RESUMED_TOAST = "Лента снова включена"
STALE = "Эта кнопка больше не работает."


# --- answers to the commands -------------------------------------------------

PAUSED = ("⏸ Лента на паузе: заказы и вакансии не приходят, настройки сохранены.\n"
          "Включить снова — /resume.")
ALREADY_PAUSED = "Лента и так на паузе. Включить — /resume."
RESUMED = "▶️ Лента снова включена — присылаю подходящие заказы и вакансии."
ALREADY_ON = "Лента и так включена. Поменять настройки — /settings."
STOPPED = "⏹ Хорошо, больше ничего не присылаю. Настройки сохранены — вернуться: /start."
ALREADY_STOPPED = "Я и так ничего не присылаю. Чтобы начать — /start."
NOT_SET_UP = "Лента ещё не настроена — это займёт минуту: /start."
WELCOME_BACK = "👋 <b>С возвращением! Лента снова включена.</b>"
# Back with /start, but paused from before /stop: the menu says so.
WELCOME_BACK_PAUSED = "👋 <b>С возвращением!</b>"
DM_ONLY = "Это работает в личке — напиши мне туда /start. /help — справка."
OLD_TEXT_LINK = ("Эта ссылка больше не работает: исходный текст заказа я больше "
                 f"не присылаю. Открой пост кнопкой «{POST_BUTTON}» на карточке.")
BANNED = "Доступ к боту закрыт."
UNKNOWN = ("Я не читаю сообщения — всё настраивается кнопками.\n"
           "/settings — настройки, /me — статистика, /help — что я умею.")


def invitation() -> str:
    """The one message a subscriber of the old feed gets: the feed they had
    is off, and setting up the new one is a minute."""
    return (
        "👋 <b>Я обновился!</b>\n\n"
        "Теперь я присылаю заказы и вакансии под твои ниши — "
        f"{_niche_list()} — с фильтром по бюджету и странам. "
        "Старая общая лента выключена.\n\n"
        "Настрой свою — это минута и бесплатно."
    )


# --- the card ----------------------------------------------------------------

# A card's title when stage 2 wrote none, by section.
UNTITLED = {"order": "Заказ", "vacancy": "Вакансия"}

# Under the title, before the niche: which section the post is in.
CARD_SECTIONS = {"order": "📝 Заказ", "vacancy": "💼 Вакансия"}
# An order that names no budget says so; a vacancy with no salary says nothing.
NO_BUDGET = "💰 Бюджет не указан"
# A vacancy's format.
WORK_FORMATS = {"remote": "🏠 удалённо", "office": "🏢 офис", "hybrid": "🔀 гибрид"}
# Over the post's own words, folded at the bottom of the card.
ORIGINAL = "📄 <i>Текст поста:</i>"


def reposts(more: int, links_html: list[str]) -> str:
    """The post's `more` other copies — the post itself is the button — a
    link each by number: «🔁 Ещё в 3 местах: 1 · 2 · 3», «местах» since a
    copy may be a chat, a subreddit or HN; and past the links shown, how many
    are not: «+40»."""
    rest = more - len(links_html)
    return (f"🔁 Ещё в {more} {plural(more, 'месте', 'местах', 'местах')}: "
            + " · ".join(links_html) + (f" +{rest}" if rest > 0 else ""))


# Under a card whose post is only a title (a LinkedIn alert's listing): the
# rest is behind the link, not in the letter. Named as the button reads.
TITLE_ONLY_ORDER = f"📭 <i>Это только заголовок заказа — описание по кнопке «{POST_BUTTON}»</i>"
TITLE_ONLY_VACANCY = f"📭 <i>Это только заголовок вакансии — описание по кнопке «{POST_BUTTON}»</i>"
PITCH_BUTTON = "📨 Отписал"
PITCHED_BUTTON = "✅ Отписал"

PITCH_ON = "Отмечено — видно только тебе. Если по ошибке, нажми ещё раз."
PITCH_OFF = "Отметка снята."
PITCH_ALREADY_ON = "Уже отмечено — карточка обновлена."
PITCH_ALREADY_OFF = "Отметки уже нет — карточка обновлена."


def order_gone(days: int, cannot: str = "отметить её уже нельзя") -> str:
    """A tap on a card older than orders are kept: what it can no longer do,
    said without the database the reader never sees."""
    return f"Эта карточка старше {days} {plural(days, 'дня', 'дней', 'дней')} — {cannot}."


# What «Блок» on a card that old can no longer do, and what still can.
BAN_GONE = "заблокировать автора с неё уже нельзя, только командой /block"


# --- after setup -------------------------------------------------------------

# How many of the last day's posts a user who has just set up is sent, and
# how far back they are looked for.
SAMPLE_SIZE = 5
SAMPLE_HOURS = 24


def sample_head(n: int) -> str:
    """The one line above the posts a user who has just set up is sent."""
    return (f"👇 Вот что подошло бы тебе за последние сутки — {n} "
            f"{plural(n, 'объявление', 'объявления', 'объявлений')}. Дальше буду присылать "
            "новые сразу, как появятся.")


SAMPLE_NONE = ("🗂 За последние сутки под твои настройки ничего не нашлось. Новое пришлю "
               "сразу, как появится. Чтобы приходило больше — выбери больше направлений "
               "или смягчи фильтры: /settings.")


# --- /me ---------------------------------------------------------------------

# The ranges /me breaks down by section, niche and place, in days, today
# included.
ME_DAYS = (7, 30)
# The two it says in a line each: today alone, and everything since /start.
ME_TODAY, ME_ALL = 1, 0
# Every range /me reads, in the order it shows them (account.own_numbers).
ME_SPANS = (ME_TODAY, *ME_DAYS, ME_ALL)
# How far back /me counts what the user's filters kept from them, in days:
# what the orders are kept for (store.prune_seen), since it is counted off
# them when asked and nowhere written down.
KEPT_DAYS = 7

# Where a card came from, as a user's own numbers name it: place key
# (telegram._place) -> (icon, name), in the order /me lists them. A forum's
# letters are «Форумы»: that they came by mail is nobody's business but the
# reader's.
LINKEDIN = "linkedin"
PLACES = {
    "telegram": ("💬", "Telegram"),
    "reddit": ("👽", "Reddit"),
    "hn": ("🟧", "Hacker News"),
    LINKEDIN: ("📬", "LinkedIn"),
    "mail": ("📬", "Форумы"),
}

ME_HEAD = "📊 <b>Твоя лента</b>"
ME_PAUSED = "⏸ Сейчас на паузе — заказы и вакансии не приходят. Включить: /resume"
ME_EMPTY = ("Карточек пока не было: они приходят, как только появляется "
            "заказ или вакансия под твои настройки. Поменять их — /settings.")


def me_html(spans: list[tuple[int, dict[str, int]]], kept: dict[str, int] | None = None,
            settings: users.Settings | None = None, paused: bool = False) -> str:
    """/me: for each (days, numbers) — store.user_numbers over those days —
    the cards that came and how many times «Отписал» was pressed, the week
    and the month by section, niche and place; then what the user's filters
    kept from them over the last KEPT_DAYS (`kept`, match.why_not's reasons
    counted; `settings` names the thresholds). A line each, read at a glance.
    HTML."""
    lines = [ME_HEAD]
    if paused:
        lines.append(ME_PAUSED)
    if any(numbers.get("cards") for _, numbers in spans):
        lines += numbers_lines(spans)
    else:
        lines += ["", ME_EMPTY]
    if held := kept_lines(kept or {}, settings or users.Settings()):
        lines += ["", *held, "Смягчить фильтры — в настройках."]
    return "\n".join(lines)


def numbers_lines(spans: list[tuple[int, dict[str, int]]]) -> list[str]:
    """A user's own numbers, a block a range, a blank line before each. A
    wider range that says no more than the one before it — the month of
    someone who came this week — is left out."""
    lines: list[str] = []
    last: dict[str, int] | None = None
    for days, numbers in spans:
        if numbers == last:
            continue
        lines += ["", *_span(days, numbers)]
        last = None if days == ME_TODAY else numbers
    return lines


def _span_title(days: int) -> str:
    if days == ME_TODAY:
        return "Сегодня"
    if days == ME_ALL:
        return "За всё время"
    return f"За {days} {plural(days, 'день', 'дня', 'дней')}"


def _marked(cards: int, pitched: int) -> str:
    """«📨 «Отписал»: 5 (21%)»: the marks, and their share of the cards when
    there is one to speak of. A mark counts on the day of the tap, so a
    range can hold more marks than cards; no share is said of that."""
    share = f" ({round(100 * pitched / cards)}%)" if 0 < pitched <= cards else ""
    return f"📨 «Отписал»: {pitched}{share}"


def _span(days: int, numbers: dict[str, int]) -> list[str]:
    """One range of a user's own numbers: the cards and the marks, and for a
    week or a month the cards by section — each with its own marks — by niche
    and by where they came from, when there were any."""
    cards, pitched = numbers.get("cards", 0), numbers.get("pitched", 0)
    lines = [f"<b>{_span_title(days)}:</b> "
             f"{cards} {plural(cards, 'карточка', 'карточки', 'карточек')}"
             f" · {_marked(cards, pitched)}"]
    if not cards or days not in ME_DAYS:
        return lines
    sections = [f"{icon} {name} {numbers[f'cards:{key}']}"
                + (f" (📨 {marks})" if (marks := numbers.get(f"pitched:{key}")) else "")
                for key, (icon, name, _) in SECTIONS.items() if numbers.get(f"cards:{key}")]
    lines.append(" · ".join(sections))
    found = [f"{n.icon} {n.label} {numbers[f'cards:niche:{n.key}']}"
             for n in catalog.CATALOG if numbers.get(f"cards:niche:{n.key}")]
    if found:
        lines.append(" · ".join(found))
    places = [f"{icon} {name} {numbers[f'cards:src:{key}']}"
              for key, (icon, name) in PLACES.items() if numbers.get(f"cards:src:{key}")]
    if places:
        lines.append(" · ".join(places))
    return lines


def kept_lines(kept: dict[str, int], s: users.Settings) -> list[str]:
    """What the user's own filters kept from them (`kept`: {reason: posts},
    match.FILTERS), a line a filter under how many in all — nothing when
    they kept nothing. The country and its currency are one line, as they
    are one choice."""
    budget = budget_button(s.min_budget_usd).removeprefix("от ")
    salary = salary_button(s.min_salary_usd).removeprefix("от ")
    rows = [
        (kept.get("budget", 0), f"💰 бюджет ниже {budget}"),
        (kept.get("no_budget", 0), "💰 бюджет не указан"),
        (kept.get("salary", 0), f"💵 зарплата ниже {salary}"),
        (kept.get("no_salary", 0), "💵 зарплата не указана"),
        (kept.get("format", 0), "🏠 формат работы"),
        (kept.get("country", 0) + kept.get("currency", 0), "🌍 страна или валюта"),
    ]
    total = sum(n for n, _ in rows)
    if not total:
        return []
    week = f"{KEPT_DAYS} {plural(KEPT_DAYS, 'день', 'дня', 'дней')}"
    return [f"🔎 <b>За {week} фильтры скрыли {total} "
            f"{plural(total, 'объявление', 'объявления', 'объявлений')}:</b>",
            *(f"{label} — {n}" for n, label in rows if n)]


# --- the owner's view --------------------------------------------------------

# The states besides getting cards, as /users and the product block of /stats
# count them now: one flag each, so a user can be in two.
USER_STATES = (
    ("paused", "⏸ на паузе"),
    ("stopped", "⏹ остановили"),
    ("unreachable", "📵 заблокировали бота"),
    ("banned", "🚫 забанены"),
)
# What users did over a period, as the product block of /stats and the recap
# count it (store.user_stats): every time, so one user can be in two.
USER_MOVES = (
    ("user:paused", "⏸ поставили на паузу"),
    ("user:stopped", "⏹ остановили бота"),
    ("user:unreachable", "📵 заблокировали бота"),
    ("user:resumed", "▶️ включили снова"),
)
# The steps of the setup, as the owner's funnel names them (users.STEPS, in
# its order).
SETUP_STEPS = ("/start", "разделы", "ниши", "направления", "фильтры", "сводка", "готово")
# How many of the newest users /users lists, and how many /users топ.
LATEST_USERS = 10
TOP_USERS = 10
# How many quiet users /users тихие names before it says how many more.
QUIET_USERS = 30
USERS_USAGE = ("Так: /users — все пользователи; /users тихие — у кого лента включена, "
               "а карточек нет; /users топ — кто больше всех откликался за неделю.")
# The days /users calls "this week", today included, as /me's first range.
WEEK = ME_DAYS[0]


def _when(at: float, year: bool = False) -> str:
    """dd.mm HH:MM in RECAP_TZ, the bot's clock, with the year if asked."""
    if not at:
        return "—"
    return f"{datetime.fromtimestamp(at, config.tz()):{'%d.%m.%Y %H:%M' if year else '%d.%m %H:%M'}}"


def who(user: users.User) -> str:
    """«Анна @anna» — the name Telegram last showed and the username. HTML."""
    name = html.escape(user.name or "без имени")
    return f"{name} @{html.escape(user.username)}" if user.username else name


def state(user: users.User) -> str:
    """Where a user stands, in a few words: every flag that keeps cards from
    them, or that they get them."""
    found = [label for on, label in (
        (user.banned, "🚫 забанен(а)"), (not user.reachable, "📵 заблокировал(а) бота"),
        (user.stopped, "⏹ остановил(а) бота"), (user.paused, "⏸ на паузе"),
        (not user.set_up, "⏳ не настроил(а) ленту")) if on]
    return " · ".join(found) or "✅ получает карточки"


def stopped_at(user: users.User) -> str:
    """Where in the setup someone who has not finished it stopped, for /user:
    the furthest step they saw. Nothing for one who has, or who only pressed
    /start — or came before the steps were counted."""
    if user.set_up or not 0 < user.reached < len(SETUP_STEPS):
        return ""
    return f"Настройку бросил(а) на шаге «{SETUP_STEPS[user.reached]}»"


def _filter_lines(filters: dict[str, dict]) -> list[str]:
    """How the users who get cards set their filters, a line a filter: how
    many chose each threshold, how many hide what names no pay, the formats
    and the countries left out. Only the lines that have a number."""
    lines = []
    for key, icon, name, button, unnamed in (
            ("budget", "💰", "Бюджет", budget_button, "без бюджета"),
            ("salary", "💵", "Зарплата", salary_button, "без зарплаты")):
        chosen = filters.get(key) or {}
        parts = [f"{button(amount).lower()} {chosen[amount]}" for amount in sorted(chosen)]
        if hidden := (filters.get("hide") or {}).get(key):
            parts.append(f"скрывают «{unnamed}» {hidden}")
        if parts:
            lines.append(f"{icon} {name}: " + " · ".join(parts))
    if out := filters.get("formats"):
        lines.append("🏠 Не берут формат: " + " · ".join(
            f"{format_name(f)[1]} {out[f]}" for f in facts.WORK_FORMATS if out.get(f)))
    if out := filters.get("markets"):
        lines.append(f"{LEFT_OUT} Исключили: " + " · ".join(
            f"{m.label} {out[m.country]}" for m in users.MARKETS if out.get(m.country)))
    return lines


def users_html(counts: dict[str, int], today: dict[str, int],
               sections: dict[str, int], niches: dict[str, int],
               latest: list[users.User], filters: dict[str, dict] | None = None) -> str:
    """/users: how many there are, came and used the bot (`counts`, the
    week's store.user_counts; `today`, today's), in which state; what the
    users who get cards chose (`sections`, `niches`: how many chose each) and
    how they set their filters (`filters`, telegram._spread); the newest of
    them."""
    c = counts
    lines = [
        "👥 <b>Пользователи</b>", "",
        (f"Всего <b>{c['total']}</b>: настроили ленту {c['set_up']}, "
         f"не настроили {c['total'] - c['set_up']}"),
        (f"Новых: сегодня {today['new']}, за {WEEK} {plural(WEEK, 'день', 'дня', 'дней')} "
         f"{c['new']} (настроили {c['new_set_up']})"),
        (f"Активных за {WEEK} {plural(WEEK, 'день', 'дня', 'дней')}: {c['active']} — "
         "получили карточку или пользовались ботом"),
        f"✅ Получают карточки: {c['gets_cards']}",
        " · ".join(f"{label} {c[key]}" for key, label in USER_STATES),
        "", "<b>Что выбрали</b> те, кто получает карточки:",
    ]
    if c["gets_cards"]:
        lines.append(" · ".join(f"{icon} {name} {sections.get(key, 0)}"
                                for key, (icon, name, _) in SECTIONS.items()))
        lines.append(" · ".join(f"{n.icon} {n.label} {niches.get(n.key, 0)}"
                                for n in catalog.CATALOG))
        lines += _filter_lines(filters or {})
    else:
        lines.append("никто пока не получает.")
    lines += ["", f"<b>Последние {len(latest)}</b>" if latest else "<b>Пока никого</b>"]
    lines += [f"• {who(u)} · <code>{u.id}</code> · {_when(u.joined)} · {state(u)}"
              for u in latest]
    if latest:
        lines += ["", "Подробно о ком-то — /user id или @username",
                  "Ещё: /users тихие · /users топ"]
    return "\n".join(lines)


def quiet_html(people: list[users.User]) -> str:
    """/users тихие: whose feed has been on all week and sent nothing."""
    days = f"{WEEK} {plural(WEEK, 'день', 'дня', 'дней')}"
    if not people:
        return f"🔇 <b>Тихих нет</b>: у всех, кто получает карточки, за {days} была хотя бы одна."
    lines = [f"🔇 <b>Тихие — {len(people)}</b>",
             f"Лента включена, а за {days} не пришло ни одной карточки: настройки у́же, "
             "чем то, что публикуют. Что их фильтры скрыли — в /user.", ""]
    lines += [f"• {who(u)} · <code>{u.id}</code> · с {_when(u.joined)}"
              for u in people[:QUIET_USERS]]
    if len(people) > QUIET_USERS:
        lines.append(f"…и ещё {len(people) - QUIET_USERS}")
    return "\n".join(lines)


def top_html(rows: list[tuple[users.User, int, int]]) -> str:
    """/users топ: who pressed «Отписал» most this week, and the cards each
    was sent."""
    days = f"{WEEK} {plural(WEEK, 'день', 'дня', 'дней')}"
    if not rows:
        return f"🏆 За {days} карточек никому не приходило."
    lines = [f"🏆 <b>Кто больше откликался за {days}</b>", ""]
    lines += [f"{i}. {who(u)} · <code>{u.id}</code> · 📨 {marks} · "
              f"{cards} {plural(cards, 'карточка', 'карточки', 'карточек')}"
              for i, (u, cards, marks) in enumerate(rows, 1)]
    return "\n".join(lines)


def user_html(user: users.User, spans: list[tuple[int, dict[str, int]]],
              kept: dict[str, int] | None = None, admin: bool = False) -> str:
    """/user: who they are, where they stand, their plan, since when and
    when last, their settings, and their own numbers over `spans` and what
    their filters kept from them (`kept`) — what /me shows them."""
    marks = (["👑 админ"] if admin else []) + (["🗂 из старой ленты"] if user.legacy else [])
    lines = [
        f"👤 <b>{who(user)}</b> · <code>{user.id}</code>",
        state(user),
        f"План: <b>{html.escape(user.plan)}</b>" + (" · " + " · ".join(marks) if marks else ""),
        f"С нами с {_when(user.joined, year=True)} · последний раз {_when(user.active)}",
        "", "<b>Настройки</b>" + ("" if user.set_up else " (настройка не закончена)"),
        user_summary(user),
    ]
    if stopped := stopped_at(user):
        lines.insert(2, stopped)
    lines += numbers_lines(spans)
    if held := kept_lines(kept or {}, user.settings):
        lines += ["", *held]
    return "\n".join(lines)


def user_usage(command: str) -> str:
    return f"Укажи пользователя: /{command} id или /{command} @username — их видно в /users."


def user_not_found(ref: str) -> str:
    return (f"Не нашёл пользователя «{html.escape(ref[:64])}». Подойдёт id или @username — "
            "их видно в /users. Пользователь — тот, кто нажимал /start.")


def ban_admin(user: users.User) -> str:
    return (f"{who(user)} — админ (ADMIN_IDS), его не забанить: бан на админов не действует, "
            "чтобы владелец не мог закрыть бот сам от себя.")


def banned(user: users.User, dropped: int) -> str:
    return (f"🚫 {who(user)} забанен(а): карточки и рассылки больше не приходят, на любую "
            "команду бот отвечает «Доступ к боту закрыт»."
            + (f" Убрано из очереди: {dropped}." if dropped else "")
            + f"\nСнять — /unban {user.id}")


def already_banned(user: users.User) -> str:
    return f"{who(user)} уже забанен(а). Снять — /unban {user.id}"


def unbanned(user: users.User) -> str:
    return (f"✅ {who(user)} разбанен(а): бот снова отвечает, карточки — по настройкам "
            "с ближайшего заказа.")


def not_banned(user: users.User) -> str:
    return f"{who(user)} и так не забанен(а)."


PLAN_USAGE = "Так: /plan id или @username — какой план сейчас; /plan id план — сменить."


def plans_line() -> str:
    return "Планы: " + ", ".join(users.plans()) + "."


def plan_shown(user: users.User) -> str:
    return f"План {who(user)}: <b>{html.escape(user.plan)}</b>. {plans_line()}"


def plan_unknown(plan: str) -> str:
    return f"Плана «{html.escape(plan[:32])}» нет. {plans_line()}"


def plan_set(user: users.User, plan: str, changed: bool) -> str:
    if not changed:
        return f"У {who(user)} и так план <b>{html.escape(plan)}</b>."
    return f"✅ План {who(user)}: <b>{html.escape(plan)}</b>."


# --- /broadcast ----------------------------------------------------------------

# The longest text a broadcast takes: Telegram's 4096 characters, less room
# for the preview's lines over it.
BROADCAST_CHARS = 3800
BROADCAST_USAGE = (
    "Напиши текст сразу после команды:\n/broadcast Привет! У бота новая ниша — …\n\n"
    "Жирный, курсив и ссылки сохранятся. Сначала покажу, как это будет выглядеть, "
    "и отправлю только после «Отправить».")
BROADCAST_SEND = "📣 Отправить"
BROADCAST_CANCEL = "Отмена"
BROADCAST_CANCELLED = "Рассылка отменена — никто её не получил."
BROADCAST_NOBODY = "Отправлять некому: все остановили бота, забанены или заблокировали его."
BROADCAST_DRY = "🧪 DRY_RUN: рассылка не отправлена — что и кому ушло бы, записано в лог."
BROADCAST_GONE = "Этой рассылки уже нет."
BROADCAST_ADMINS = "Рассылку отправляют только админы."
BROADCAST_STATES = {"sending": "уже отправляется", "done": "уже отправлена",
                    "cancelled": "отменена"}


def broadcast_state(broadcast_id: int, state: str) -> str:
    """A tap on a preview whose broadcast is past its draft: where it is."""
    return f"Рассылка #{broadcast_id} {BROADCAST_STATES[state]}."


def broadcast_too_long(n: int) -> str:
    return f"Слишком длинно: {n} символов, а влезает {BROADCAST_CHARS}. Сократи и пришли снова."


def broadcast_preview(text: str, readers: int) -> str:
    """The preview: whom it goes to, then the text exactly as they get it."""
    return (f"📣 <b>Рассылка — предпросмотр.</b> Получат {readers}: все, кроме тех, кто "
            "остановил бота, забанен или заблокировал его, — в том числе те, кто на паузе "
            "и кто ещё не закончил настройку. Ниже — ровно то, что придёт:\n"
            f"━━━━━━━━━━\n{text}")


def broadcast_queued(broadcast_id: int, readers: int) -> str:
    return (f"📣 Рассылка #{broadcast_id} пошла: {readers} "
            f"{plural(readers, 'получатель', 'получателя', 'получателей')}. Карточки заказов "
            "идут первыми, рассылка — в промежутках. Пришлю отчёт, когда она разойдётся.")


def broadcast_report(row) -> str:
    """When a broadcast has left the queue: how many it reached, how many
    could not be sent, how many were dropped for a reader gone since."""
    lines = [f"📣 <b>Рассылка #{row['id']} разошлась</b>",
             f"✅ Доставлено: {row['sent']} из {row['queued']}"]
    if row["lost"]:
        lines.append(f"⚠️ Не доставлено: {row['lost']} — Telegram не принял, "
                     "подробности в /logs outbox")
    if row["skipped"]:
        lines.append(f"Пропущено: {row['skipped']} — с начала рассылки остановили бота, "
                     "забанены или заблокировали его")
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
    ("settings", "разделы, ниши, бюджет, зарплата, страны"),
    ("me", "сколько пришло и сколько отмечено «Отписал»"),
    ("pause", "поставить ленту на паузу"),
    ("resume", "снова присылать"),
    ("help", "что я умею"),
    ("stop", "больше ничего не присылать (настройки сохранятся)"),
)
# The one command a group sees in its menu.
GROUP_COMMAND = ("help", "что я умею")


def support(contact: str) -> str:
    """The line of /help that says whom to write to (SUPPORT_CONTACT)."""
    return (f"<p>Вопрос, или нужна ниша, которой здесь нет? Напиши {html.escape(contact)}"
            " — отвечает человек.</p>")


def help_html(commands: list[str], contact: str = "") -> str:
    """/help for everyone, rich HTML: what the bot does, the two sections, the
    buttons on a card, the commands (`commands`, written out by the caller),
    and whom to write to, when SUPPORT_CONTACT names anyone (`contact`)."""
    return (
        "<h3>🤖 Что я умею</h3>"
        f"<p>Присылаю свежие заказы и вакансии для фрилансеров: {_niche_list()}. "
        f"Читаю {READS} и отсеиваю рекламу, резюме, спам и работу без оплаты.</p>"
        "<h4>Два раздела</h4>"
        + _ul([f"<b>{icon} {name}</b> — {about}" for icon, name, about in SECTIONS.values()])
        + "<p>Разделы, ниши, минимальный бюджет заказа, зарплату и формат работы "
        "в вакансии, страны, которые не нужны, выбираешь ты — в /settings.</p>"
        "<h4>Кнопки под карточкой</h4>"
        + _ul([
            f"<b>{POST_BUTTON}</b> — заказ или вакансия там, где их опубликовали",
            ("<b>📨 Отписал</b> — отметка для себя, что отклик клиенту отправлен: "
             "видно только тебе, повторное нажатие снимает её"),
        ])
        + "<h4>Команды</h4>" + _ul(commands)
        + (support(contact) if contact else "")
        + "<p>Это бесплатно.</p>"
    )
