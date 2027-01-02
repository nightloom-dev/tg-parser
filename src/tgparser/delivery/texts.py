"""Everything the bot says to its users, in one place, so that it can be read
and reworded together: the greeting, every setup and settings screen and its
buttons, the summary, the answers to /pause, /resume and /stop, the refusal a
banned user gets, the invitation the old feed's subscribers get, the words on
a card and its buttons, the answers to «Отписал» and «Беру», a group's feed -
its screens, the notices about it and what the bot says in the group -
/help and the command menu.
And the owner's view of the users - /users, /user, /ban, /unban, /forget,
/plan, /broadcast - since it names users, their settings and their numbers in
the very words of the screens above.

This file is the Russian; texts_en.py is the English of everything in it a
user reads, under the same names, and the last section here - the language -
is how a caller that reads `texts.NAME` gets its reader's (docs/bot.md,
Languages). A text added here is added there.

Russian, short, on «ты», one question per screen. One word for one thing:
a «карточка» is the bot's message about an order or a vacancy and a «пост»
the original it leads to; the «лента» is the cards coming, on, «на паузе» or
«остановлена»; the bot «присылает» and never «показывает»; a filter is
«фильтр», and a press of «Отписал» is an «отклик». A dash is a plain «-»:
the long one and the middle one are never written, in either language.
tests/test_ux.py holds the screens to it. Niches and countries are
named from their catalogs (core/niches.py, core/users.py), never here: a niche
added there shows up on every screen without a line changing in this file.
The rest of the admins' texts - /status, /stats, the alerts, the lines only
an admin's card carries - stay with the code that draws them in telegram.py.
"""

import html
import sqlite3
import sys
import time
import types
from collections.abc import Collection, Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta

from ..core import config, facts, users
from ..core import niches as catalog
from ..core.match import PLAN

# --- the sections, as every screen names them --------------------------------

# section key (facts.SECTIONS) -> (icon, name, what it is). The vacancy's icon
# is the one its card opens with.
SECTIONS = {
    "order": ("📝", "Заказы", "разовая работа: проект, задача, почасовая оплата"),
    "vacancy": ("💼", "Вакансии", "работа в штат"),
}


def _niche_list() -> str:
    """«💻 разработка, 🎨 дизайн, 🎬 видео», from the catalog."""
    return ", ".join(f"{n.icon} {_lowered(n.label)}" for n in catalog.CATALOG)


def _lowered(name: str) -> str:
    """A name in the middle of a sentence: its first letter small, the rest as
    written - «web3», but «3D-графика», not «3d-графика»."""
    return name[:1].lower() + name[1:]


def _ul(items: list[str]) -> str:
    return "<ul>" + "".join(f"<li>{item}</li>" for item in items) + "</ul>"


def niche_label(key: str, sub: str | None = None) -> str:
    """A niche's name, or one of its sub-niches', by their keys."""
    return catalog.label(key, sub)


def tags(niches: object) -> str:
    """A card's niche line: «💻 Разработка: Боты», a niche per part."""
    return catalog.tags(niches, niche_label)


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
# The same way out of a filter opened from the setup's summary, where «Готово»
# is the button that finishes the setup.
PART_TO_SUMMARY = "← К проверке"
# From the niches to their sub-niches, in /settings: «Дальше» there read as
# one more step of a setup that is long over.
TO_SUBS = "Направления →"
SETTINGS = "⚙️ Настройки"
# The user's own numbers (/me), from the menu of /settings.
STATS = "📊 Статистика"
PAUSE = "⏸ Поставить на паузу"
RESUME = "▶️ Включить ленту"
# What is chosen, and what is left out.
CHOSEN = "✅"
LEFT_OUT = "🚫"
ALL_SUBS = "Все направления"
ALL_FORMATS = "Любой формат"
# The answers to BUDGET_BODY's last question and to SALARY_BODY's, the chosen
# one marked «✅». Each names what it is about: they stand under the
# thresholds, which are another question's.
NO_BUDGET_SHOW = "Без бюджета - присылать"
NO_BUDGET_HIDE = "Без бюджета - не присылать"
NO_SALARY_SHOW = "Без зарплаты - присылать"
NO_SALARY_HIDE = "Без зарплаты - не присылать"
# The parts of /settings, each changed on its own, in the menu's order.
PARTS = {"sec": "🗂 Разделы", "nic": "🧩 Ниши", "bud": "💰 Бюджет", "sal": "💵 Зарплата",
         "fmt": "🏠 Формат работы", "mkt": "🌍 Страны", "reg": "🛂 Мой регион",
         "src": "📡 Источники"}


def section_button(key: str, chosen: bool) -> str:
    """«📝 Заказы», and «✅ Заказы» once chosen: the mark takes the icon's place."""
    icon, name, _ = SECTIONS[key]
    return f"{CHOSEN if chosen else icon} {name}"


def niche_button(niche: catalog.Niche, chosen: bool) -> str:
    return f"{CHOSEN if chosen else niche.icon} {niche.label}"


def checked(label: str, chosen: bool) -> str:
    """A sub-niche, a budget: «✅» in front once chosen."""
    return f"{CHOSEN} {label}" if chosen else label


def money(amount: float) -> str:
    """«$1 000», «$3.50»: the sign first, the thousands apart, cents only
    where there are any."""
    return (f"${amount:,.0f}" if amount == int(amount) else f"${amount:,.2f}").replace(",", " ")


def cost(plan: str, months: int = 1, code: users.PromoCode | None = None) -> str:
    """A term's price as a screen shows it: «$10», or on sale (users.SALE) or
    with a promo code the price before it beside it, «$2 (было $10)» (the
    owner, 2026-11-30).
    A button shows `money(users.price(…))` alone."""
    now, was = users.price(plan, months, code), users.PRICES[(plan, months)]
    return money(now) if now == was else f"{money(now)} (было {money(was)})"


def stars_sum(amount: int) -> str:
    """«2 450 ⭐»: Telegram Stars, the thousands apart as money's are."""
    return f"{amount:,} ⭐".replace(",", " ")


def _stars(plan: str, months: int, code: users.PromoCode | None = None) -> int | None:
    """A term's price in Telegram Stars, or None while Stars sell nothing
    (STARS_PER_USD 0)."""
    rate = config.cfg.stars_per_usd
    return users.stars(plan, months, rate, code) if rate > 0 else None


def _crypto() -> bool:
    """Whether a plan can be paid in crypto: Heleket is set up."""
    return bool(config.cfg.heleket_merchant and config.cfg.heleket_key)


def budget_button(amount: int) -> str:
    """A threshold as its button names it - «$300», no «от»: the screen's
    title asks «от какого», and three to a row leave room for little else."""
    return money(amount) if amount else "Любой"


def salary_button(amount: int) -> str:
    return money(amount) if amount else "Любая"


def format_name(key: str) -> tuple[str, str]:
    """A work format's icon and its name, as a card writes them
    (WORK_FORMATS): «🏠», «удалённо»."""
    icon, _, name = WORK_FORMATS[key].partition(" ")
    return icon, name


def format_button(key: str, wanted: bool) -> str:
    """«🏠 Удалённо», and «✅ Удалённо» once picked: as a section's."""
    icon, name = format_name(key)
    return f"{CHOSEN if wanted else icon} {name.capitalize()}"


def market_button(m: users.Market, left_out: bool) -> str:
    return f"{LEFT_OUT if left_out else m.flag} {market_name(m)}"


def region_button(r: users.Region, chosen: bool) -> str:
    """«🇪🇺 Европа», and «✅ Европа» once chosen: as a section's."""
    return f"{CHOSEN if chosen else r.icon} {r.label}"


def place_button(place: str, left_out: bool) -> str:
    """«👽 Reddit», and «🚫 Reddit» once left out: as a country's."""
    icon, name = PLACES[place]
    return f"{LEFT_OUT if left_out else icon} {name}"


def market_name(m: users.Market) -> str:
    """«Россия (₽)»: a country and its currency, one choice, written one way
    on its button, in the summary and in /me; «США» alone, as a country
    left out without its currency."""
    return f"{m.label} ({m.sign})" if m.sign else m.label


# --- the screens -------------------------------------------------------------

# Where the posts come from, as the greeting and /help say it: LinkedIn and
# the forums by their alert letters, never by reading the sites themselves.
READS = "Telegram-чаты, Reddit, Hacker News, LinkedIn и профильные форумы"


def greeting() -> str:
    return (
        "👋 <b>Привет! Я ищу свежие заказы и вакансии для фрилансеров и присылаю "
        "их, как только нахожу.</b>\n\n"
        f"Читаю {READS}, отсеиваю рекламу, резюме и спам.{_closed_after()}\n\n"
        f"Ниши: {_niche_list()}.\n\n"
        f"🎁 Первые {users.TRIAL_DAYS} дней - пробный {plan_name(users.TRIAL_PLAN)}, бесплатно: "
        f"{_feed(users.TRIAL_PLAN)}. {_after_trial(users.TRIAL_PLAN)}.\n\n"
        "Настройка займёт минуту - и сразу пришлю, что нашлось за последние сутки."
    )


def step(n: int, total: int, title: str) -> str:
    """A setup screen's heading: where in the setup it is, and its question."""
    return f"<b>Шаг {n} из {total} · {title}</b>"


def part(title: str) -> str:
    """The same screen opened from /settings: no steps, the change is one."""
    return f"<b>{title}</b>"


TITLES = {
    "sec": "Что присылать?",
    "nic": "Какая ниша?",
    "bud": "От какого бюджета?",
    "sal": "От какой зарплаты в месяц?",
    "fmt": "Какой формат работы?",
    "mkt": "Какие страны исключить?",
    "reg": "Где ты живёшь?",
    "src": "Какие источники исключить?",
}


def sections_body() -> str:
    lines = [f"{icon} <b>{name}</b> - {about}." for icon, name, about in SECTIONS.values()]
    return "\n".join(lines) + ("\n\nВыбери одно. Нужны и заказы, и вакансии - второй раздел "
                               "можно добавить в /settings, на тарифе "
                               f"{plan_name(users.more_profiles(1)[0][1])}.")


NICHES_BODY = "Одна ниша на профиль. Направления внутри неё уточним дальше."


def sub_title(niche: catalog.Niche, n: int, of: int) -> str:
    """«💻 Разработка», and «(1 из 2)» when more than one niche is chosen."""
    return f"{niche.icon} {niche.label}" + (f" ({n} из {of})" if of > 1 else "")


SUBS_BODY = ("Какие направления? Отметь нужные - или оставь «Все направления», "
             "и придёт всё по этой нише.")

# An hourly rate is held against the threshold as a month of it
# (facts.PER_MONTH), which no user would guess from «$20/час» on a card that
# came past «от $300»: said here, with the sum.
BUDGET_BODY = ("Выбери минимум - заказы дешевле не пришлю. Всё пересчитываю в доллары, "
               "а почасовую ставку считаю как месяц работы (160 ч): $20/час = $3 200.\n\n"
               "А если бюджет не указан - присылать?")

# A LinkedIn listing is a title, a company and a place, so whoever hides
# vacancies with no salary hides nearly all of them: said before they choose.
SALARY_BODY = ("Выбери минимум - вакансии с зарплатой ниже не пришлю. Всё пересчитываю "
               "в доллары за месяц: и другие валюты, и ставку за час или за год.\n\n"
               "А если зарплата не указана - присылать? Из LinkedIn почти все "
               "вакансии такие.")

FORMATS_BODY = (f"Отметь нужные - или оставь «{ALL_FORMATS}». Вакансии, где формат "
                "не указан, придут в любом случае.")

# Either of the two leaves a post out (match.why_not), so «или»; the
# currency only where the button names one, which the dollar's does not.
MARKETS_BODY = ("Отметь страну - и я не буду присылать заказы и вакансии, если они "
                "оттуда или оплата в её валюте (она в скобках). Доллар не исключается "
                "никогда: в нём платят по всему миру.")

# One region or none: a post is kept back only when it takes performers
# from elsewhere alone, and saying so is what the examples are for.
REGIONS_BODY = ("Выбери свой регион - и я не буду присылать заказы и вакансии, где берут "
                "только тех, кто живёт в другом месте: «US only», «EU residents only», «только "
                "резиденты РФ». Все остальные приходят как раньше.\n\n"
                "СНГ - это Россия, Беларусь, Казахстан, Средняя Азия и Кавказ; Украина и "
                "Молдова - в Европе, Турция и Египет - на Ближнем Востоке.")
ANY_REGION = "Не скрывать"

# As the countries': a tick leaves a place out, and the last one stays
# (LAST_PLACE), since none at all would be no feed.
PLACES_BODY = ("Отметь источник - и я не буду присылать оттуда заказы и вакансии. "
               "Хотя бы один должен остаться.")

SUMMARY_HEAD = "<b>Почти готово! Проверь:</b>"
# Over the filters on the summary: answered already, each by its default, and
# a button each under the screen.
SUMMARY_FILTERS = ("<b>Фильтры</b> - можно настроить сейчас кнопками ниже "
                   "или потом в /settings:")
SUMMARY_ASK = "Жми «Готово» - сразу пришлю, что нашлось за последние сутки."
# Above the summary of someone who comes back to a setup they left.
RESUME_SETUP = "👋 Продолжим: твой выбор сохранён - проверь и жми «Готово»."

DONE_TEXT = (
    "🎉 <b>Готово, лента включена!</b>\n\n"
    "Сейчас пришлю, что нашлось за последние сутки, а новое - "
    "как только найду.\n\n"
    "/settings - поменять настройки\n"
    "/me - твоя статистика\n"
    "/tariff - тариф\n"
    "/pause - поставить на паузу\n"
    "/help - что я умею"
)


def done_text(user: users.User) -> str:
    """«Готово»: the feed is on, and the plan it is on - the trial, the
    first time, called one, with that nothing is owed and what comes after.
    «Готово» is drawn once, as the setup is first finished (store.finish_setup),
    and nothing can be paid before it (the plans need a feed): a plan with an
    end date is then the trial it started, or days /plan gave, free all the
    same. While Pro is everyone's (users.PROMO_UNTIL), Pro is said to come first."""
    if users.ends(user.plan) and user.paid_until is not None and user.promoted:
        return (f"{DONE_TEXT}\n\n🎁 До {PROMO_ENDS} у тебя <b>{plan_name(users.PROMO_PLAN)}</b>, "
                f"дальше пробный <b>{plan_name(user.plan)}</b> до {_day(user.paid_until)} - "
                f"всё бесплатно. Платить ничего не нужно. {_after_trial(user.plan)}, /tariff.")
    if users.ends(user.plan) and user.paid_until is not None:
        return (f"{DONE_TEXT}\n\n🎁 Пробный <b>{plan_name(user.plan)}</b> до "
                f"{_day(user.paid_until)} - бесплатно. Платить ничего не нужно. "
                f"{_after_trial(user.plan)}, /tariff.")
    return f"{DONE_TEXT}\n\n{plan_line(user)}"

MENU_HEAD = "<b>⚙️ Настройки</b>"
MENU_ASK = "Что поменять?"

# Whether the cards come, as every screen and answer says it. A stop is the
# stronger of the two flags: a user both paused and stopped is stopped.
ON, PAUSED_STATE, STOPPED_STATE = "on", "paused", "stopped"
# «🟢», not «▶️»: «▶️» is the button that turns the feed on.
STATUS_ON = "🟢 Лента включена"
STATUS_PAUSED = "⏸ <b>Лента на паузе</b> - карточки не приходят"
STATUS_STOPPED = "⏹ <b>Лента остановлена</b> - ничего не приходит"


def feed_state(user: users.User) -> str:
    return STOPPED_STATE if user.stopped else PAUSED_STATE if user.paused else ON


def status(user: users.User) -> str:
    """The menu's second line: the feed's state, in bold when it is off -
    the first thing to read for someone who wonders why nothing comes."""
    return {ON: STATUS_ON, PAUSED_STATE: STATUS_PAUSED,
            STOPPED_STATE: STATUS_STOPPED}[feed_state(user)]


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
    amount = money(s.min_budget_usd)
    return (f"💰 Бюджет от {amount} или не указан" if s.show_no_budget
            else f"💰 Бюджет от {amount}, только если указан")


def _salary_line(s: users.Settings) -> str:
    if not s.min_salary_usd:
        return ("💵 Зарплата любая, в том числе не указанная" if s.show_no_salary
                else "💵 Зарплата любая, но только если указана")
    amount = money(s.min_salary_usd)
    return (f"💵 Зарплата от {amount} в месяц или не указана" if s.show_no_salary
            else f"💵 Зарплата от {amount} в месяц, только если указана")


def _formats_line(s: users.Settings) -> str:
    wanted = [format_name(f)[1] for f in facts.WORK_FORMATS if f not in s.exclude_formats]
    if len(wanted) == len(facts.WORK_FORMATS):
        return "🏠 Формат работы: любой"
    return f"🏠 Формат работы: {', '.join(wanted)}"


def _markets_line(s: users.Settings) -> str:
    """Under the icon of the part that changes it, like every line here."""
    out = [market_name(m) for m in users.MARKETS if s.leaves_out(m)]
    return f"🌍 Исключённые страны: {', '.join(out) if out else 'нет'}"


def _region_line(s: users.Settings) -> str:
    r = users.region(s.home_region)
    return f"🛂 Мой регион: {r.label if r else 'не указан'}"


def _places_line(s: users.Settings) -> str:
    out = [name for key, (_, name) in PLACES.items() if key in s.exclude_places]
    return f"📡 Исключённые источники: {', '.join(out) if out else 'нет'}"


def _chosen_lines(s: users.Settings) -> list[str]:
    """What a user asked for: their sections and every niche, a line each."""
    return [_sections_line(s), *_niche_lines(s)]


def _filter_lines_of(s: users.Settings, budget: bool, vacancy: bool,
                     markets: bool, places: bool = True) -> list[str]:
    """How it is narrowed: the budget (when orders are on and the plan has
    it), the salary and the work format (when vacancies are), the countries
    left out and the region lived in, and the places left out (with the
    countries, when the host reads more than one place: account.places)."""
    lines = [_budget_line(s)] if budget else []
    if vacancy:
        lines += [_salary_line(s), _formats_line(s)]
    if markets:
        lines += [_markets_line(s), _region_line(s)]
        if places:
            lines.append(_places_line(s))
    return lines


def summary(s: users.Settings, budget: bool, vacancy: bool, markets: bool,
            places: bool = True) -> str:
    """The user's settings, a line each: sections, every niche, then the
    filters there are for them."""
    return "\n".join([*_chosen_lines(s),
                      *_filter_lines_of(s, budget, vacancy, markets, places)])


def _applies(user: users.User) -> tuple[bool, bool, bool]:
    """Which filters a user has: the budget only with orders on, the salary
    and the format only with vacancies on, and none of them unless their
    plan has them."""
    filters, sections = user.allows.filters, user.settings.sections
    return filters and "order" in sections, filters and "vacancy" in sections, filters


def user_summary(user: users.User, places: bool = True) -> str:
    """A user's settings as their own menu shows them; `places`, whether
    the places are among them (account: when there is more than one)."""
    return summary(user.settings, *_applies(user), places)


def summary_screen(user: users.User, places: bool = True) -> str:
    """The setup's last screen: what was chosen, then the filters - set
    apart and said to be optional, since nobody was asked about them - and
    what «Готово» brings."""
    s = user.settings
    lines = [SUMMARY_HEAD, "", *_chosen_lines(s)]
    if held := _filter_lines_of(s, *_applies(user), places):
        lines += ["", SUMMARY_FILTERS, *held]
    return "\n".join([*lines, "", SUMMARY_ASK])


# --- answers to a tap, shown for a moment on top of the chat ------------------

# One sentence, no full stop - a line over the chat, not a message.
NEED_SECTION = "Выбери раздел"
NEED_NICHE = "Выбери нишу"
NICHE_GONE = "Эта ниша уже не выбрана"
LAST_PLACE = "Нужен хотя бы один источник - сначала верни другой"
PAUSED_TOAST = "Лента на паузе"
RESUMED_TOAST = "Лента снова включена"
STOPPED_TOAST = "Лента остановлена - сначала включи её"
STALE = "Эта кнопка больше не работает"


def section_toast(key: str, came: list[str], went: list[str]) -> str:
    """A profile's section changed in /settings, when that brings filters to
    the menu or takes them away (the parts' keys): the menu the user goes
    back to is not the one they left."""
    if not came and not went:
        return ""
    said = [f"Раздел: {SECTIONS[key][1]}."]
    if came:
        said.append(f"В настройках теперь есть: {', '.join(PARTS[x] for x in came)}.")
    if went:
        said.append(f"Больше нет: {', '.join(PARTS[x] for x in went)}.")
    return " ".join(said)


def niches_off_toast(niches: list[catalog.Niche]) -> str:
    """A niche picked in a profile kept from before, which had several: the
    others go, said by name, since a profile has one niche now."""
    names = ", ".join(f"{n.icon} {n.label}" for n in niches)
    return f"В профиле одна ниша - выключены: {names}"


def niche_off_toast(niche: catalog.Niche) -> str:
    """A niche taken off while narrowed to some of its sub-niches: they go
    with it, and a niche put back starts whole - said, since the screen
    shows only a mark gone."""
    return f"{niche.icon} {niche.label}: ниша выключена, выбор направлений сброшен"


def market_toast(m: users.Market, left_out: bool) -> str:
    """A country ticked or unticked: the one screen where a tick takes away."""
    named = f"{m.label} и {m.sign}" if m.sign else m.label
    if left_out:
        return f"{LEFT_OUT} {named} - больше не присылаю"
    return f"{m.flag} {named} - снова присылаю"


def region_toast(r: users.Region | None) -> str:
    """A region chosen, or none: what it now keeps back."""
    if r is None:
        return "Посты только для других регионов снова присылаю"
    return f"{r.icon} {r.label} - не присылаю посты только для других регионов"


def place_toast(place: str, left_out: bool) -> str:
    """A place ticked or unticked: a tick takes away, as on the countries'."""
    icon, name = PLACES[place]
    if left_out:
        return f"{LEFT_OUT} {name} - больше не присылаю"
    return f"{icon} {name} - снова присылаю"


# --- profiles ----------------------------------------------------------------

NEW_PROFILE = "➕ Новый профиль"
DELETE_PROFILE = "🗑 Удалить профиль"
DELETE_YES = "🗑 Да, удалить"
DELETE_NO = "Нет, оставить"
TO_MENU = "← К настройкам"
NEW_TITLE = "Новый профиль"
NEW_SECTION_BODY = ("Профиль - это раздел, ниша и фильтры. Карточки приходят по всем "
                    "профилям сразу. Что присылать в новом?")
NEW_NICHE_BODY = "Какая ниша?"
PROFILE_EXISTS = "Такой профиль уже есть - открываю его"
PROFILE_ADDED = "Профиль добавлен - уточни направления"
PROFILE_GONE = "Этого профиля уже нет"
LAST_PROFILE = "Это единственный профиль - его можно только изменить"
DELETED = "Профиль удалён"


def profile_name(s: users.Settings) -> str:
    """«📝 Заказы · 💻 Разработка»: a profile by its section and niche."""
    sections = ", ".join(f"{SECTIONS[k][0]} {SECTIONS[k][1]}" for k in s.sections) or "-"
    niches = ", ".join(f"{n.icon} {n.label}" for n in s.chosen()) or "-"
    return f"{sections} · {niches}"


def profile_button(n: int, s: users.Settings, frozen: bool) -> str:
    """A profile's button on the menu: by its icons alone when its names are
    past a phone's width - a profile kept from before profiles, of both
    sections and every niche."""
    label = f"{'⏸' if frozen else n}. {profile_name(s)}"
    if len(label) <= 34:
        return label
    icons = " ".join(SECTIONS[k][0] for k in s.sections) + " · " + \
        " ".join(n.icon for n in s.chosen())
    return f"{'⏸' if frozen else n}. {icons}"


def frozen_line(user: users.User) -> str:
    """Over a profile the plan does not match."""
    n = user.allows.profiles
    return (f"⏸ <b>Профиль не действует</b>: на тарифе {plan_name(user.plan)} - "
            f"{n} {plural(n, 'профиль', 'профиля', 'профилей')}. Больше - в «{TARIFF}».")


def profiles_lines(user: users.User) -> list[str]:
    """The menu's list of profiles, a line each, the ones the plan does not
    match marked."""
    return [f"{'⏸' if user.frozen(pid) else i}. {profile_name(s)}"
            for i, (pid, s) in enumerate(user.every_profile, 1)]


def more_profiles(user: users.User) -> str:
    """«➕» past what the plan allows: what it allows, and where more is."""
    n = user.allows.profiles
    more = users.more_profiles(n)
    if not more:
        return f"Больше {n} {plural(n, 'профиля', 'профилей', 'профилей')} не бывает"
    where = ", ".join(f"до {m} - на {plan_name(p)}" for m, p in more)
    return (f"На тарифе {plan_name(user.plan)} - {n} {plural(n, 'профиль', 'профиля', 'профилей')}"
            f". {where[:1].upper()}{where[1:]}.")


def delete_ask(s: users.Settings) -> str:
    return (f"<b>Удалить профиль?</b>\n\n{profile_name(s)}\n\n"
            "Его настройки пропадут, карточки по нему приходить перестанут.")


# --- plans and payments ------------------------------------------------------

TARIFF = "💳 Тариф"
TO_PLANS = "← К тарифам"
PLAN_NAMES = {"free": "Free", "plus": "Plus", "pro": "Pro", "team": "Team"}


def plan_name(plan: str) -> str:
    return PLAN_NAMES.get(plan, plan)


def _day(at: float) -> str:
    """«25.11.2026», in RECAP_TZ."""
    return f"{datetime.fromtimestamp(at, config.tz()):%d.%m.%Y}"


def _clock(at: float, msk: str) -> str:
    """«14:35 МСК»: a time in RECAP_TZ, its zone named as a card names it
    (telegram._zone) - Moscow's as `msk`, in the reader's language, and any
    other by its offset."""
    when = datetime.fromtimestamp(at, config.tz())
    if config.tz().key == "Europe/Moscow":
        return f"{when:%H:%M} {msk}"
    minutes = round((when.utcoffset() or timedelta()).total_seconds() / 60)
    hours, rest = divmod(abs(minutes), 60)
    return (f"{when:%H:%M} UTC{'+' if minutes >= 0 else '−'}{hours}"
            + (f":{rest:02d}" if rest else ""))


def _place_names(places: Iterable[str]) -> str:
    return ", ".join(PLACES[p][1] for p in places)


def closed_note(closed: Collection[str]) -> str:
    """«👽 Reddit - на тарифах Pro и Team.»: the places a plan does not get
    (users.Allows.closed), each with the plans that do; empty when it gets
    every one."""
    return "\n".join(f"{PLACES[p][0]} {PLACES[p][1]} - на тарифах "
                     f"{' и '.join(map(plan_name, users.opens(p)))}." for p in closed)


def _closed_after() -> str:
    """The trial's closed_note, as a line under what the greeting reads: a
    place named there and not sent on the trial is said to be so."""
    note = closed_note(users.allows(users.TRIAL_PLAN).closed)
    return f"\n{note}" if note else ""


def _feed(plan: str) -> str:
    """How many cards a plan gives, whether with the places that are not
    every plan's, and how soon: «до 3 карточек в день, без Reddit, с
    задержкой 2 ч»."""
    a = users.allows(plan)
    cards = "все карточки" if a.daily is None else \
        f"до {a.daily} {plural(a.daily, 'карточки', 'карточек', 'карточек')} в день"
    if a.closed:
        cards += f", {'кроме' if a.daily is None else 'без'} {_place_names(a.closed)}"
    elif paid := users.paid_places():
        cards += f", включая {_place_names(paid)}"
    delay = "сразу" if not a.delay else f"с задержкой {a.delay // 3600} ч"
    return f"{cards}, {delay}"


def plan_gives(plan: str) -> str:
    """What a plan gives, in one line: the profiles, how many cards and how
    soon."""
    where = f" - в Telegram-группу, с кнопкой «{TAKE_BUTTON}»" if users.allows(plan).group \
        else ""
    return f"{_profiles(plan)}, {_feed(plan)}{where}"


def _profiles(plan: str) -> str:
    """How many profiles a plan has: «1 профиль», «до 5 профилей»."""
    n = users.allows(plan).profiles
    if n == 1:
        return "1 профиль"
    # «до» takes the genitive: «до 2 профилей», «до 21 профиля».
    return f"до {n} {plural(n, 'профиля', 'профилей', 'профилей')}"


def _after_trial(plan: str) -> str:
    """What comes after the trial of `plan`, said where a user meets it: the
    feed goes on, on the default plan's terms, and what `plan` costs."""
    return (f"Потом лента продолжит работать на {plan_name(users.DEFAULT_PLAN)}: "
            f"{_feed(users.DEFAULT_PLAN)}"
            + (f". {plan_name(plan)} - {cost(plan)} в месяц" if (plan, 1) in users.PRICES else ""))


def plan_line(user: users.User) -> str:
    """Where the user stands: the plan and until when - and, while Pro is
    everyone's (users.PROMO_UNTIL), that they are on Pro until then."""
    if user.promoted:
        held = _held(user)
        return (f"💳 Сейчас <b>{plan_name(users.PROMO_PLAN)}</b> до {PROMO_ENDS}, "
                f"потом {held[0].lower()}{held[1:]}")
    return f"💳 {_held(user)}{_then(user)}"


def _then(user: users.User) -> str:
    """The plan bought on the trial, waiting for it (users.waits), as the
    plan line goes on: «, потом <b>Pro</b> до 02.01.2027»."""
    if not user.next_plan or user.paid_until is None:
        return ""
    return (f", потом <b>{plan_name(user.next_plan)}</b> до "
            f"{_day(user.paid_until + user.next_term)}")


def _held(user: users.User) -> str:
    """The plan the user holds and until when: «Тариф <b>Plus</b> до 29.11.2026»."""
    name = f"<b>{plan_name(user.plan)}</b>"
    if not users.ends(user.plan):
        return f"Тариф {name}: {plan_gives(user.plan)}"
    if user.paid_until is None:
        return f"Тариф {name}, без срока"
    return f"Тариф {name} до {_day(user.paid_until)}"


def code_line(code: users.PromoCode) -> str:
    """The promo code a user applied: what it takes off, and until when."""
    return (f"🎁 <b>Промокод {code.code}:</b> скидка {code.percent}% на одну покупку любого "
            f"тарифа, до {_day(code.until)} {_clock(code.until, MSK)}.")


# Where plans are sold, while a promo code runs that this user has not used:
# the button, what it asks, the empty field's own words (64 characters at
# most), and the answer to a word that is no code. What asks is found again by
# its text (account._asked_code): no markup in either.
CODE_BUTTON = "🎁 Ввести промокод"
CODE_ASK = "🎁 Напиши промокод сюда - и цены станут со скидкой."
CODE_FIELD = "Промокод"
CODE_UNKNOWN = "Такого промокода нет. Проверь, как он написан, и отправь ещё раз."


def code_ended(code: str) -> str:
    return f"Промокод {code} больше не действует."


def code_spent(code: str) -> str:
    return f"Промокод {code} у тебя уже сработал: он на одну покупку."


def plans_screen(user: users.User, offers: bool, code: users.PromoCode | None = None) -> str:
    """/tariff, the first of two steps: where the user stands, what each plan
    gives and costs a month - at the promo code's price once one is applied -
    and, when `offers`, that a plan's button below leads to its terms."""
    lines = [f"<b>{TARIFF}</b>", plan_line(user), ""]
    if code:
        lines += [code_line(code), ""]
    if users.on_sale():
        lines[2:2] = [SALE_LINE, ""]
    for key in users.plans():
        group = " за группу" if users.allows(key).group else ""
        price = f" · {cost(key, 1, code)} в месяц{group}" if (key, 1) in users.PRICES else ""
        lines.append(f"<b>{plan_name(key)}</b> - {plan_gives(key)}{price}")
    lines += ["", "Профиль - это раздел (заказы или вакансии), ниша и фильтры."]
    if offers:
        lines.append("Выбери тариф кнопкой ниже - срок (от недели) и сумма на следующем шаге.")
    lines.append(f"Ленту в группу - «{TEAM_BUTTON}»: личный тариф от этого не меняется.")
    return "\n".join(lines)


def plan_button(plan: str, code: users.PromoCode | None = None) -> str:
    """A plan on /tariff: the button that opens its terms."""
    return f"{plan_name(plan)} - {money(users.price(plan, 1, code))} в месяц"


def terms_screen(plan: str, code: users.PromoCode | None = None) -> str:
    """The second step: the plan chosen, what it gives, and that the buttons
    below are its terms, each with its sum. Where the user stands is the
    first step's to say: two plans named here would read as one."""
    gives = plan_gives(plan)
    return "\n".join([
        f"<b>{TARIFF} {plan_name(plan)}</b>", "",
        f"{gives[:1].upper()}{gives[1:]}.", "",
        *([code_line(code), ""] if code else []),
        f"Выбери срок. {term_days()} {pay_ways()} Срок прибавится к текущему, "
        "а при переходе с Plus на Pro оставшиеся дни пересчитаю по цене. "
        "Купленное на пробном периоде начнётся после него.",
    ])


def pay_ways() -> str:
    """How a plan is paid, as the screens of its terms say it: in Telegram
    Stars, in crypto, or either - whichever the owner turned on. With
    neither, the stub's test invoice stands in for crypto, as it always
    has."""
    if config.cfg.stars_per_usd <= 0:
        return "Оплата - криптовалютой."
    if _crypto():
        return "Оплата - звёздами Telegram (Stars) или криптовалютой."
    return "Оплата - звёздами Telegram (Stars)."


def term_days() -> str:
    """What a term named in months is: counted in days (users.TERMS), so «1
    месяц» bought on 1 March ends on 31 March. Said where a term is picked,
    before it is paid."""
    month, year = users.TERMS[1], users.TERMS[12]
    return (f"Месяц - {month} {plural(month, 'день', 'дня', 'дней')}, 12 месяцев - "
            f"{year} {plural(year, 'день', 'дня', 'дней')}.")


def _term(months: int) -> str:
    return {0: "1 неделя", 1: "1 месяц", 3: "3 месяца",
            12: "12 месяцев"}.get(months, f"{months} мес.")


def _for_term(months: int) -> str:
    """«на 1 неделю»: a term as an invoice says it."""
    return "на " + _term(months).replace("неделя", "неделю")


def buy_button(plan: str, months: int, code: users.PromoCode | None = None) -> str:
    """A term of a plan and its sum - in Stars first while they are sold,
    since the button opens an invoice in them. The plan is not named: the
    button stands on that plan's own screen."""
    usd, stars = money(users.price(plan, months, code)), _stars(plan, months, code)
    return f"{_term(months)} - " + (f"{stars_sum(stars)} ({usd})" if stars else usd)


def invoice_text(plan: str, months: int, usd: int, payment_id: int, until: float,
                 test: bool = False) -> str:
    """An invoice, by its number - what support finds it by - and until
    when it can be paid: shown again, it may have minutes left. How to pay,
    in steps, for someone who never paid in crypto - no coin named, since
    which are offered is the owner's Heleket setting. An exchange takes its
    withdrawal fee out of the sum sent, and what arrives short buys nothing
    by itself: said before it is paid, not after."""
    head = f"🧾 <b>Счёт №{payment_id}: {plan_name(plan)} {_for_term(months)} - {money(usd)}</b>"
    if test:
        return (f"{head}\n\n🧪 Оплата ещё не подключена - это тестовый счёт. Кнопка ниже "
                "проводит его так, будто деньги пришли.")
    return (f"{head}\n\nОплата криптовалютой, счёт действует до {_clock(until, MSK)}.\n\n"
            f"1. Нажми «{pay_button(usd)}» ниже - откроется страница оплаты.\n"
            "2. Выбери там монету и сеть.\n"
            "3. Переведи ровно ту сумму, что покажет страница, с биржи или кошелька. "
            "Комиссию биржи за вывод добавь сверху: если придёт меньше, тариф сам не "
            "включится.\n"
            "4. Тариф включится сам через несколько минут после того, как сеть подтвердит "
            "перевод, и я напишу.\n\n"
            "Картой оплатить нельзя. Что-то пошло не так - напиши в /support и назови "
            "номер счёта.")


def pay_button(usd: int) -> str:
    return f"💳 Оплатить {money(usd)}"


def stars_invoice_text(plan: str, months: int, usd: int, stars: int, payment_id: int,
                       until: float, crypto: bool) -> str:
    """An invoice in Telegram Stars, by its number - what support finds it
    by - and until when it can be paid. Stars are bought in Telegram's own
    payment window when there are too few, so a first-timer is told where
    they come from; the plan turns on as soon as Telegram says they were
    paid. With `crypto`, that the button under it pays in crypto instead.
    Telegram asks a bot to say that its own support does not help with a
    bot's purchases: whom to write to is said with it."""
    head = (f"🧾 <b>Счёт №{payment_id}: {plan_name(plan)} {_for_term(months)} - "
            f"{stars_sum(stars)}</b>")
    return (f"{head}\n\nОплата звёздами Telegram (Stars), счёт действует до "
            f"{_clock(until, MSK)}.\n\n"
            f"1. Нажми «{stars_pay_button(stars)}» ниже - Telegram откроет окно оплаты.\n"
            "2. Не хватает звёзд - Telegram предложит докупить их там же.\n"
            "3. Тариф включится сразу после оплаты, и я напишу.\n\n"
            + (f"Удобнее криптовалютой? Нажми «{CRYPTO_PAY}» - {money(usd)}.\n\n"
               if crypto else "")
            + "Что-то пошло не так - напиши в /support и назови номер счёта: поддержка "
            "Telegram с покупками в ботах не помогает.")


def stars_pay_button(stars: int) -> str:
    return f"Оплатить {stars_sum(stars)}"


# Under an invoice in Stars: the same term in crypto instead.
CRYPTO_PAY = "₿ Оплатить криптовалютой"


def stars_title(plan: str, months: int) -> str:
    """An invoice in Stars as Telegram's payment window names it: 32
    characters at most."""
    return f"{plan_name(plan)} · {_term(months)}"[:32]


def stars_about(plan: str, months: int, payment_id: int) -> str:
    """What Telegram's payment window says an invoice in Stars is for: the
    plan, its term in days and what it gives, and the invoice's number. 255
    characters at most."""
    days = users.TERMS[months]
    return (f"Тариф {plan_name(plan)} на {days} {plural(days, 'день', 'дня', 'дней')}: "
            f"{plan_gives(plan)}. Счёт №{payment_id}.")[:255]


# Telegram's payment window, when the bot says no before the Stars are taken:
# an invoice closed, run out or not this one's, or not this person's.
STARS_GONE = "Этот счёт уже закрыт - открой новый в /tariff."
STARS_NOT_YOURS = "Этот счёт выставлен не тебе - свой открой в /tariff."


def stars_back_notice(payment_id: int, stars: int, twice: bool) -> str:
    """To whoever paid: Stars that came on their invoice and bought no plan
    went back to them - a second payment of an invoice paid already, or one
    the plan could not be given for. The admins are told too, and the
    number is what support finds it by."""
    if twice:
        return (f"↩️ Счёт №{payment_id} уже был оплачен, поэтому вторую оплату вернул: "
                f"{stars_sum(stars)} снова у тебя.")
    return (f"↩️ <b>Оплата по счёту №{payment_id} пришла, но тариф по ней включить не "
            f"получилось</b> - {stars_sum(stars)} вернул.\n\nМы уже знаем. Если тариф нужен, "
            f"напиши в /support и назови номер счёта - №{payment_id}.")


TEST_PAY = "✅ Оплачено (тест)"
INVOICE_FAILED = "Не получилось выставить счёт - попробуй через пару минут."
# billing.OPEN_MOST invoices are open: a new one is not made.
INVOICES_OPEN = ("Уже открыто несколько счетов - оплати один из них или подожди, "
                 "пока они истекут: каждый действует час.")
INVOICE_GONE = "Этого счёта уже нет."
NO_OFFER = "Этот тариф сейчас не купить."
# The plans opened while Pro is free for everyone (users.PROMO_UNTIL).
# When it ends (users.PROMO_UNTIL), as the lines that say it name it.
PROMO_ENDS = "26.11, 16:00 МСК"
PROMO = f"🎁 Сейчас Pro бесплатно у всех - ты и так на Pro до {PROMO_ENDS}"


def pay_soon(team: list[str]) -> str:
    return "Оплата скоро появится" + (f" - пока напиши {contacts(team)}" if team else "") + "."


def paid_notice(user: users.User) -> str:
    """A payment settled. A pause from before a /stop the payment lifted is
    still the user's, and said, with the button that lifts it."""
    if user.next_plan:
        # Bought on the trial: it waits for the trial's end (users.waits).
        head = (f"✅ <b>Оплата получена!</b>\n\n{plan_line(user)}.\n"
                f"{plan_name(user.next_plan)} начнётся сам, когда закончится пробный период. "
                f"Нужен сразу - «{start_now_button(user.next_plan)}» ниже, оставшиеся дни "
                "пробного пересчитаю по цене.")
    else:
        head = f"✅ <b>Оплата получена!</b>\n\n{plan_line(user)}: {plan_gives(user.plan)}."
    return head + _plan_next(user)


def given_notice(user: users.User) -> str:
    """A plan given by an admin with /plan, to the person who now holds it."""
    until = f" до {_day(user.paid_until)}" if user.paid_until else " без срока"
    return (f"🎁 <b>Тебе выдан {plan_name(user.plan)}</b>{until}: {plan_gives(user.plan)}."
            + _plan_next(user))


def _plan_next(user: users.User) -> str:
    """What to do with a plan just paid for or given."""
    return (("\nДобавить профили - /settings." if user.allows.profiles > 1 else "")
            + (f"\n\n⏸ Лента пока на паузе - включить кнопкой «{RESUME}» ниже."
               if user.paused else ""))


def payment_trouble_notice(payment_id: int, usd: int, status: str) -> str:
    """To whoever paid: money came on their invoice and no plan of it -
    short of the sum (`wrong_amount`), held or returned by the provider, a
    refund of it that failed, or paid and not settled. The admins are told too
    (payment_trouble), and the number is what support finds it by."""
    why = {"wrong_amount": f"Пришло меньше {money(usd)}: скорее всего, биржа вычла из суммы свою "
                           "комиссию за вывод.\n\n",
           "refund_fail": "Платёжный сервис пытался вернуть платёж, и возврат не прошёл.\n\n",
           "paid": "", "paid_over": ""}.get(
        status, "Платёжный сервис задержал платёж или вернул его.\n\n")
    return (f"⚠️ <b>Оплата по счёту №{payment_id} пришла, но тариф сам не включился.</b>\n\n"
            f"{why}Мы уже знаем и разберёмся. Чтобы было быстрее, напиши в /support и назови "
            f"номер счёта - №{payment_id}.")


def payment_failed_notice(payment_id: int) -> str:
    """To whoever opened it: the provider closed an invoice on an error of
    the payment (`fail`, `system_fail`), which may follow money sent. The
    admins are told too (payment_failed), and the number is what support
    finds it by."""
    return (f"⚠️ <b>Оплата по счёту №{payment_id} не прошла</b>: платёжный сервис сообщил "
            "об ошибке.\n\nЕсли деньги уже ушли, напиши в /support и назови номер счёта - "
            f"№{payment_id}: разберёмся. Оплатить заново можно новым счётом в /tariff.")


def invoice_expired_notice(payment_id: int) -> str:
    """To whoever opened it: an invoice ran out with nothing paid. A
    payment the network confirms after that is still settled, and says so:
    whoever sent one waits rather than pays twice."""
    return (f"⌛ Счёт №{payment_id} истёк - оплата по нему не пришла. Оплатить можно новым "
            "счётом в /tariff.\n\nЕсли ты уже отправил платёж, а сеть его ещё подтверждает, "
            "ничего делать не нужно: как только он дойдёт, тариф включится сам и я напишу.")


def ending_notice(user: users.User) -> str:
    """The day before a plan ends."""
    free = plan_name(users.DEFAULT_PLAN)
    return (f"⏳ Тариф <b>{plan_name(user.plan)}</b> закончится {_day(user.paid_until or 0)}. "
            f"Потом - {free}: {plan_gives(users.DEFAULT_PLAN)}.\nПродлить - кнопкой ниже.")


def next_started_notice(user: users.User) -> str:
    """The trial over, and the plan bought on it begun (store.start_next):
    `user` as before, the trial's end and what waited."""
    nxt = user.next_plan or ""
    return (f"Пробный период закончился, включён <b>{plan_name(nxt)}</b> до "
            f"{_day((user.paid_until or 0) + user.next_term)}: {plan_gives(nxt)}.")


def start_now_button(plan: str) -> str:
    return f"⚡ {plan_name(plan)} сейчас"


def started_now(user: users.User) -> str:
    """The toast of «⚡ сейчас»: the plan on, and until when."""
    return f"⚡ {plan_name(user.plan)} включён до {_day(user.paid_until or 0)}"


# «⚡ сейчас» tapped when nothing waits: tapped twice, or the trial ended.
NOTHING_WAITS = "Он уже включён - вот тарифы."
# Over /tariff's plans while users.SALE runs.
SALE_LINE = "🔥 <b>Кибернеделя:</b> цены ниже до конца 6 декабря."


def ended_notice(plan: str) -> str:
    free = plan_name(users.DEFAULT_PLAN)
    return (f"Тариф <b>{plan_name(plan)}</b> закончился, теперь {free}: "
            f"{plan_gives(users.DEFAULT_PLAN)}. Вернуть - кнопкой ниже.")


# The plan the notice of a spent day points at: the cheapest with no limit.
UNCAPPED = "plus"


def capped_notice(daily: int) -> str:
    return (f"На тарифе {plan_name(users.DEFAULT_PLAN)} - {daily} "
            f"{plural(daily, 'карточка', 'карточки', 'карточек')} в день, на сегодня они "
            f"кончились: новое подходящее до завтра не пришлю. На {plan_name(UNCAPPED)} - "
            f"{_feed(UNCAPPED)}.")


# --- a group's feed: the Team plan ------------------------------------------

# «Беру» on a group's card.
TAKE_BUTTON = "🙋 Беру"
TAKE_ON = "Карточка твоя - остальные это видят. Нажми ещё раз, чтобы отпустить"
TAKE_OFF = "Отпущено - карточка снова свободна"
TAKE_FREE = "Карточка уже свободна - обновил"
TAKE_MINE = "Уже твоя - обновил"
TAKE_GONE = "взять её уже нельзя"
TAKE_DM = "«Беру» работает только в группе"


def taken_button(name: str) -> str:
    return f"✋ Взял: {name[:24]}"


def taken_line(name: str) -> str:
    return f"✋ <b>Взял: {html.escape(name)}</b>"


def take_held(name: str) -> str:
    """A tap on a card someone else took."""
    return f"Уже взяли: {name[:48]}. Отпустить может только тот, кто взял"


TEAM_BUTTON = "👥 Team для группы"
GROUPS_BUTTON = "👥 Мои группы"
GROUP_ADD = "➕ Добавить в группу"
GROUP_RENEW = "💳 Продлить Team"
GROUP_OPEN = "👥 Открыть группу"
TO_GROUPS = "← Мои группы"
GROUP_SETTINGS = "⚙️ Настроить ленту группы"
NEW_GROUP = "⏳ Новая группа"


def _title(group: users.User) -> str:
    """«Дизайн-студия» - a group by its name, escaped; one not added yet has none."""
    return f"«{html.escape(group.name)}»" if group.name else "новая группа"


def _group_terms() -> list[tuple[str, int]]:
    """The group's plans and terms on sale, (plan, months), in PRICES' order."""
    return [(plan, months) for plan, months in users.PRICES if users.allows(plan).group]


def team_screen(has_groups: bool, code: users.PromoCode | None = None) -> str:
    """What the group's plan is, how it is connected, and what it costs."""
    terms = _group_terms()
    plan = terms[0][0] if terms else users.DEFAULT_PLAN
    prices = " · ".join(buy_button(p, m, code) for p, m in terms)
    return "\n".join([
        f"<b>👥 {plan_name(plan)} - лента в Telegram-группу</b>", "",
        f"Карточки приходят не в личку, а в вашу Telegram-группу: {_profiles(plan)}, "
        f"{_feed(plan)}. Под каждой - кнопка «{TAKE_BUTTON}»: кто нажал первым, тот взял, "
        "остальные видят, кто.",
        "Платит один человек - владелец группы, цена за группу. Твой личный тариф "
        "от этого не меняется.", "",
        f"<b>Цена:</b> {prices}", *([code_line(code)] if code else []), term_days(), "",
        "1. Оплати кнопкой ниже.",
        f"2. Нажми «{GROUP_ADD}» и выбери группу - ссылка одноразовая.",
        "3. Ленту группы сразу настрою как твой первый профиль. Поменять её можешь ты "
        f"и админы группы - в «{GROUPS_BUTTON}».",
        *(["", f"Продлить группу, которая уже есть, - в «{GROUPS_BUTTON}»."] if has_groups
          else []),
    ])


# Why a group's feed does not go there, in the order group_state looks:
# (what to check, a word for a list, the line for its screen).
_GROUP_STATES = (
    (lambda g: not g.allows.group, "Team закончился",
     "⏹ <b>Team закончился</b> - карточки в группу не идут"),
    (lambda g: not g.set_up, "бот ещё не в группе",
     f"⏳ <b>Бот ещё не в группе</b> - добавь его кнопкой «{GROUP_ADD}»"),
    (lambda g: not g.present, "бота убрали из группы",
     "📵 <b>Бота убрали из группы</b> - карточки туда не идут. Добавь его снова"),
    (lambda g: not g.can_post, "боту нельзя писать",
     "🔇 <b>Боту нельзя писать в группе</b> - дай ему право отправлять сообщения "
     "и напиши в группе /settings"),
)


def group_state(group: users.User, short: bool = False) -> str:
    """Whether the group's feed goes there, and if not, why - in a few
    words for a list when `short`."""
    for off, word, line in _GROUP_STATES:
        if off(group):
            return word if short else line
    return "лента идёт" if short else "🟢 Лента идёт в группу"


def group_plan_line(group: users.User) -> str:
    """The group's plan and until when; a group past its Team, that it ended."""
    if not group.allows.group:
        return f"💳 Тариф Team закончился - «{GROUP_RENEW}» ниже"
    return plan_line(group)


def group_head(group: users.User) -> str:
    """A group's name, where its feed stands, and its plan - or, once Team
    ended, which button brings it back, the state having said it ended."""
    plan = (group_plan_line(group) if group.allows.group
            else f"Вернуть ленту - «{GROUP_RENEW}» ниже")
    return f"<b>👥 Группа {_title(group)}</b>\n{group_state(group)}\n{plan}"


def group_button(group: users.User) -> str:
    """A group's button in «Мои группы»: its name, or that it is not added."""
    if not group.set_up:
        return NEW_GROUP
    mark = "🟢" if group.gets_cards else "⏸"
    label = f"{mark} {group.name or 'Группа'}"
    return label if len(label) <= 34 else label[:33] + "…"


def groups_screen(groups: list[users.User]) -> str:
    """«Мои группы»: the groups the user pays for, a line each."""
    lines = [f"<b>{GROUPS_BUTTON}</b>", ""]
    if not groups:
        lines.append("Групп пока нет. Team - лента заказов и вакансий в Telegram-группу, "
                     f"с кнопкой «{TAKE_BUTTON}» на карточке.")
        return "\n".join(lines)
    for g in groups:
        when = f" до {_day(g.paid_until)}" if g.paid_until and g.allows.group else ""
        lines.append(f"• {_title(g)}{when} - {group_state(g, short=True)}")
    lines += ["", "Открой группу, чтобы поменять её ленту или продлить."]
    return "\n".join(lines)


def group_plans_screen(group: users.User, offered: bool = True,
                       code: users.PromoCode | None = None) -> str:
    """A group's plan and what renewing it costs - or, for a plan given with
    no end (`offered` False), that there is nothing to renew."""
    terms = _group_terms()
    plan = terms[0][0] if terms else users.DEFAULT_PLAN
    head = [f"<b>💳 Team для группы {_title(group)}</b>", group_plan_line(group), ""]
    if not offered:
        return "\n".join([*head, "Тариф без срока - продлевать нечего."])
    prices = " · ".join(buy_button(p, m, code) for p, m in terms)
    return "\n".join([
        *head, f"{plan_name(plan)}: {plan_gives(plan)}.", f"<b>Цена:</b> {prices}",
        *([code_line(code)] if code else []), "",
        f"{term_days()} {pay_ways()} Срок прибавится к текущему; личный тариф не меняется.",
    ])


def team_paid_notice(group: users.User) -> str:
    """A Team payment settled: for a group not added yet, how to add it."""
    head = f"✅ <b>Оплата получена!</b> Team для группы {_title(group)}"
    if group.set_up:
        return f"{head} до {_day(group.paid_until or 0)}."
    return (f"✅ <b>Оплата получена!</b> Team до {_day(group.paid_until or 0)}.\n\n"
            f"Теперь добавь меня в группу кнопкой «{GROUP_ADD}» - ссылка одноразовая. "
            "Ленту группы сразу настрою как твой первый профиль; поменять её можно в "
            f"«{GROUPS_BUTTON}».")


def team_given_notice(group: users.User) -> str:
    """A Team group given by an admin with /plan: how to add the bot to it."""
    until = f" до {_day(group.paid_until)}" if group.paid_until else " без срока"
    return (f"🎁 <b>Тебе выдан Team</b>{until}.\n\n"
            f"Добавь меня в группу кнопкой «{GROUP_ADD}» - ссылка одноразовая. "
            "Ленту группы сразу настрою как твой первый профиль; поменять её можно в "
            f"«{GROUPS_BUTTON}».")


def group_bound_notice(group: users.User) -> str:
    return (f"✅ Группа {_title(group)} подключена - карточки пойдут туда. Ленту группы "
            f"я настроил как твой первый профиль; поменять - «{GROUP_OPEN}».")


def group_kept_notice(group: users.User) -> str:
    """A link used in the chat of a group whose Team ended: that group
    renewed, with the feed it had - whoever set it up."""
    return (f"✅ Группа {_title(group)} снова подключена - карточки пойдут туда. Ленту "
            f"группы оставил такой, какой её настроили раньше; поменять - «{GROUP_OPEN}».")


def team_link_held(group: users.User, chat: str | None, payment_id: int | None) -> str:
    """A Team link used in a chat whose feed runs already: nothing changed
    there, the link still works in another group, and the term paid for
    runs from the payment."""
    where = f"группе «{html.escape(chat)}»" if chat else "группе"
    invoice = f" с номером счёта #{payment_id}" if payment_id else ""
    return (f"⚠️ Ссылку Team открыли в {where}, но туда уже идёт лента - её я не менял. "
            f"Ссылка по-прежнему работает: добавь меня в другую группу кнопкой «{GROUP_ADD}». "
            f"Срок новой группы идёт с оплаты - до {_day(group.paid_until or 0)}. Если вторая "
            f"лента не нужна, напиши в поддержку (/support){invoice}.")


def group_removed_notice(group: users.User) -> str:
    return (f"📵 Меня убрали из группы {_title(group)} - карточки туда не идут. Вернуть - "
            "добавь меня в группу снова; срок Team при этом идёт.")


def group_muted_notice(group: users.User) -> str:
    return (f"🔇 В группе {_title(group)} мне запретили писать - карточки туда не идут. "
            "Дай боту право отправлять сообщения, а потом напиши в группе /settings - "
            "по ответу я пойму, что снова могу писать.")


def group_back_notice(group: users.User) -> str:
    if not group.allows.group:
        return (f"Я снова могу писать в группу {_title(group)}, но Team там закончился - "
                f"карточки не идут. Вернуть - «{GROUP_RENEW}».")
    return f"🟢 Я снова могу писать в группу {_title(group)} - карточки опять идут туда."


def group_ending_notice(group: users.User) -> str:
    return (f"⏳ Team для группы {_title(group)} закончится {_day(group.paid_until or 0)}: "
            "потом карточки в группу приходить перестанут. Продлить - кнопкой ниже.")


def group_ended_notice(group: users.User) -> str:
    return (f"Team для группы {_title(group)} закончился - карточки туда больше не идут. "
            "Вернуть - кнопкой ниже.")


GROUP_ENDED = ("⏹ Тариф Team закончился - карточек здесь больше не будет. Продлить может "
               f"владелец: в личке с ботом /settings → «{GROUPS_BUTTON}» → «{GROUP_RENEW}».")
# What the bot says in a group.
GROUP_HOW = ("👋 Привет! Ленту заказов и вакансий в группу подключают в личке со мной: "
             f"/tariff → «{TEAM_BUTTON}». После оплаты придёт ссылка, по которой меня "
             "добавляют в группу.")
GROUP_BOUND = ("✅ <b>Лента подключена</b>: сюда будут приходить заказы и вакансии. "
               f"«{TAKE_BUTTON}» на карточке - взять её себе: кто нажал первым, тот "
               "взял, остальные видят, кто. Настраивают ленту владелец и админы группы - "
               "/settings.")
GROUP_TOKEN_USED = ("Эта ссылка уже использована или неверна. Новую даёт владелец: "
                    f"/tariff → «{TEAM_BUTTON}» в личке со мной.")
GROUP_ALREADY = "Лента в эту группу уже подключена. Кто её настраивает - /settings."
GROUP_GONE = ("Этой группы у тебя уже нет: её ленту настраивают владелец и админы "
              "группы")
GROUP_NOT_ADDED = f"Сначала добавь бота в группу - кнопка «{GROUP_ADD}»"
GROUP_PAY_OWNER = "Платит за группу её владелец"
GROUP_CHECK_FAILED = "Не получилось спросить Telegram, админ ли ты в группе. Попробуй ещё раз"
HERE_NO_TOPICS = "В этой группе нет веток - лента идёт в общий чат."
HERE_NOT_YOURS = "Ветку для ленты выбирает владелец группы или её админ."


def _topic(group: users.User) -> str:
    """The topic a group's feed goes to, as the screens name it."""
    if not group.thread:
        return "основная (General)"
    return f"«{group.thread_name}»" if group.thread_name else "выбранная через /here"


def topic_button(group: users.User) -> str:
    return f"🧵 Ветка: {_topic(group)}"


def topic_screen(group: users.User) -> str:
    return ("🧵 <b>Ветка для ленты</b>\n\n"
            f"Сейчас карточки идут сюда: {html.escape(_topic(group))}.\n\n"
            "Сменить: напиши /here в нужной ветке группы - лента пойдёт туда. /here в "
            "основной ветке вернёт её туда. Это может владелец группы или её админ.")


def here_set(thread: bool) -> str:
    """/here done: the feed goes to this topic, or to General."""
    return ("✅ Теперь лента группы идёт сюда, в эту ветку." if thread
            else "✅ Теперь лента группы идёт в основную ветку.")


def group_who(group: users.User, owner: users.User | None) -> str:
    """/settings in a group: who sets its feed up, and where."""
    name = html.escape(owner.name) if owner and owner.name else "владелец"
    return (f"Ленту этой группы настраивают {name} (владелец) и админы группы - в личке "
            f"со мной, кнопкой ниже. {group_state(group)}.")


# --- answers to the commands -------------------------------------------------

# A pause holds the cards and nothing else; a stop holds everything, the
# bot's own news with them (store.broadcast_send). Each answer says its half.
PAUSED = ("⏸ <b>Лента на паузе</b>: карточки не приходят, настройки сохранены. То, что "
          "найдётся за время паузы, потом не придёт.\n"
          "Редкие новости бота по-прежнему будут приходить; чтобы не приходило совсем "
          "ничего - /stop.\n"
          "Включить - /resume.")
ALREADY_PAUSED = "Лента уже на паузе. Включить - /resume."
PAUSE_WHEN_STOPPED = "⏹ Лента уже остановлена - ничего не приходит. Включить - /resume."
RESUMED = ("▶️ <b>Лента снова включена</b> - присылаю новые заказы и вакансии под твои "
           "настройки.")
ALREADY_ON = "Лента уже включена. Поменять настройки - /settings."
# /resume, not /start: /start brings back a pause set before the stop
# (decisions.md), and whoever reads this wants the cards.
STOPPED = ("⏹ Хорошо, больше ничего не присылаю - ни карточек, ни новостей бота. "
           "Настройки сохранены, вернуться - /resume.")
ALREADY_STOPPED = "Я уже ничего не присылаю. Вернуться - /resume."
# The same two for someone with no feed to come back to.
STOPPED_NEW = "⏹ Хорошо, больше ничего не присылаю. Вернуться и настроить ленту - /start."
ALREADY_STOPPED_NEW = "Я уже ничего не присылаю. Настроить ленту - /start."


def plan_runs(user: users.User) -> str:
    """After /pause's or /stop's answer, for a plan with an end date: its days
    run on. A payer may take a pause for a freeze, and a stopped one is not
    even told the day before it ends. Nothing for a plan with no end."""
    if not users.ends(user.plan) or user.paid_until is None:
        return ""
    return (f"\n💳 Тариф <b>{plan_name(user.plan)}</b> при этом идёт до {_day(user.paid_until)}: "
            "пока лента выключена, его дни не замораживаются.")


NOT_SET_UP = "Лента ещё не настроена - это займёт минуту: жми кнопку ниже или /start."
WELCOME_BACK = "👋 <b>С возвращением! Лента снова включена.</b>"
# Back with /start, but paused from before /stop: said, with the way out.
WELCOME_BACK_PAUSED = ("👋 <b>С возвращением! Лента пока на паузе</b>: пауза была ещё до "
                       f"/stop. Включить - кнопка «{RESUME}» ниже.")
DM_ONLY = "Это работает в личке - напиши мне туда /start. /help - что я умею."
OLD_TEXT_LINK = ("Эта ссылка больше не работает: текст поста я отдельно больше "
                 f"не присылаю. Открой пост кнопкой «{POST_BUTTON}» на карточке.")
BANNED = "Доступ к боту закрыт."
# Said once to someone who wrote or tapped faster than anybody could, and
# then nothing for account.PACE_REST seconds (half a minute).
TOO_FAST = "Слишком много сообщений и нажатий подряд. Подожди полминуты, и я снова отвечу."


def banned_notice(team: list[str]) -> str:
    """What a banned user is told in the DM, whatever they write: the
    refusal, and whom to write to (telegram.support_team) if it is a mistake."""
    return BANNED + (f" Если это ошибка - напиши {contacts(team)}." if team else "")


# Anything written in the DM that no command takes. A paused user writes
# «почему ничего не приходит?»: the state comes first when the feed is off.
_UNKNOWN_TEXT = "Я понимаю только кнопки и команды из меню."
_UNKNOWN_COMMAND = "Такой команды у меня нет."
_UNKNOWN_WHERE = ("/settings - настройки, /me - статистика, /help - что я умею, "
                  "/support - написать человеку.")
_UNKNOWN_OFF = {
    PAUSED_STATE: f"{STATUS_PAUSED}. Включи её кнопкой ниже или командой /resume.",
    STOPPED_STATE: f"{STATUS_STOPPED}. Включи её кнопкой ниже или командой /resume.",
}


_UNKNOWN_ON = f"{STATUS_ON} - новое пришлю, как только найду."


def unknown(state: str = ON, command: bool = False) -> str:
    """The feed's state first, whatever it is: «а где заказы?» is what
    people write, and it is the answer; then that nobody reads this."""
    lead = _UNKNOWN_COMMAND if command else _UNKNOWN_TEXT
    return f"{_UNKNOWN_OFF.get(state, _UNKNOWN_ON)}\n\n{lead}\n{_UNKNOWN_WHERE}"


def invitation() -> str:
    """The one message a subscriber of the old feed gets: the feed they had
    is off, and setting up the new one is a minute."""
    return (
        "👋 <b>Я обновился!</b>\n\n"
        "Старая общая лента выключена - теперь у каждого своя: только заказы "
        f"и вакансии под твои ниши ({_niche_list()}), с фильтрами по бюджету, "
        "зарплате, формату работы и странам.\n\n"
        "Пока ты её не настроишь, ничего приходить не будет. "
        f"Настройка займёт минуту, а первые {users.TRIAL_DAYS} дней - пробный "
        f"{plan_name(users.TRIAL_PLAN)}, бесплатно."
    )


# --- the card ----------------------------------------------------------------

# A card's title when stage 2 wrote none, by section.
UNTITLED = {"order": "Заказ", "vacancy": "Вакансия"}

# Under the title, before the niche: which section the post is in.
CARD_SECTIONS = {"order": "📝 Заказ", "vacancy": "💼 Вакансия"}
# An order that names no budget says so; a vacancy with no salary says nothing.
NO_BUDGET = "💰 Бюджет не указан"
# What a card's pay line opens with, by section: the icons of the two
# filters that read it, so «💵» is a salary on every screen.
PAY_ICONS = {"order": "💰", "vacancy": "💵"}


def per_month(usd: int) -> str:
    """Beside a rate on a card, the month of it the filters compared
    (facts.PER_MONTH): «≈ $3 200/мес»."""
    return f"≈ {money(usd)}/мес"
# A vacancy's format.
WORK_FORMATS = {"remote": "🏠 удалённо", "office": "🏢 офис", "hybrid": "🔀 гибрид"}
# The bot's clock as a card names it when it is Moscow's; any other is an
# offset, which needs no words.
MSK = "МСК"
# The platforms a card names in words of its own; the rest are proper names.
CARD_PLATFORMS = {"boards": "Доски вакансий", "mail": "Почта"}
# Over the post's own words, folded at the bottom of the card.
ORIGINAL = "📄 <i>Текст поста:</i>"


# How many of a post's other copies a card links to; past them, a count.
REPOSTS_SHOWN = 3


def reposts(more: int, links_html: list[str]) -> str:
    """The post's `more` other copies - the post itself is the button - a
    link each, named by where it leads (telegram._link_name): «🔁 Ещё в 3
    местах: @chat · r/forhire · HN», «местах» since a copy may be a chat, a
    subreddit or HN; and past the links shown, how many are not: «+40»."""
    rest = more - len(links_html)
    return (f"🔁 Ещё в {more} {plural(more, 'месте', 'местах', 'местах')}: "
            + " · ".join(links_html) + (f" +{rest}" if rest > 0 else ""))


# How likely whoever wrote the post is a bot, and what gave it away: the signs
# of bots.judge. A guess, and worded as one.
BOT_CHANCE = "🤖 Вероятность, что автор - бот: {n}%"
BOT_SIGNS = {
    "program": "это аккаунт бота в Telegram",
    "nameless": "нет @имени",
    "hidden": "невидимые символы в тексте",
    "copies": "тот же текст у других аккаунтов",
    "busy": "пишет слишком часто",
    "new": "новый аккаунт",
    "repeats": "повторяет один текст",
}
# A copy in a chat with no public name, as its link is named.
PRIVATE_CHAT = "закрытый чат"
# Under a card whose only link is into such a chat: the button opens nothing
# for whoever is not in it, and says nothing about why.
PRIVATE_POST = "🔒 <i>Чат закрытый: пост откроется, только если ты в нём состоишь</i>"
# Under a card whose post is only a title (a LinkedIn alert's listing): the
# rest is behind the link, not in the letter.
TITLE_ONLY = "📭 <i>Это только заголовок - описание по кнопке ниже</i>"
PITCH_BUTTON = "📨 Отписал"
PITCHED_BUTTON = "✅ Отписал"

PITCH_ON = "Отмечено: отклик отправлен. Видно только тебе. Нажми ещё раз - сниму."
PITCH_OFF = "Отметка снята"
PITCH_ALREADY_ON = "Уже отмечено - карточка обновлена"
PITCH_ALREADY_OFF = "Отметки уже нет - карточка обновлена"


# What «Отписал» on a card that old can no longer do.
PITCH_GONE = "изменить отметку уже нельзя"


def order_gone(days: int, cannot: str | None = None) -> str:
    """A tap on a card older than orders are kept: what it can no longer do
    (the mark, unless told another), said without the database the reader
    never sees."""
    return (f"Эта карточка старше {days} {plural(days, 'дня', 'дней', 'дней')}"
            f" - {cannot or PITCH_GONE}.")


# What «Блок» on a card that old can no longer do, and what still can.
BAN_GONE = "заблокировать автора с неё уже нельзя, только командой /block"


# --- after setup -------------------------------------------------------------

# How many of the last day's posts a user who has just set up is sent, and
# how far back they are looked for.
SAMPLE_SIZE = 5
SAMPLE_HOURS = 24


def sample_head(n: int, total: int) -> str:
    """The one message above the cards a user who has just set up is sent:
    `n` of them, of the `total` the last day had for their settings - and
    what the two buttons under each are for, said once, here."""
    cards = f"{n} {plural(n, 'карточка', 'карточки', 'карточек')}"
    if total > n:
        found = (f"👇 Вот {n} {plural(n, 'самая свежая карточка', 'самые свежие карточки', 'самых свежих карточек')} "
                 f"под твои настройки - всего за последние сутки их было {total}.")
    else:
        found = f"👇 Вот что нашлось под твои настройки за последние сутки: {cards}."
    return (f"{found}\n\n«{POST_BUTTON}» ведёт к заказу или вакансии, а «{PITCH_BUTTON}» - "
            "отметка для себя, что отклик отправлен.")


def sample_none(hidden: int) -> str:
    """The same message when the last day had nothing: that it is not a
    fault, and - when the user's own filters hid something (`hidden`) - that
    loosening them is the way to more."""
    lead = "🔎 За последние сутки под твои настройки ничего не нашлось."
    if hidden:
        return (f"🔎 За последние сутки под твои настройки ничего не прошло: {hidden} "
                f"{plural(hidden, 'карточку', 'карточки', 'карточек')} скрыли твои фильтры - "
                "их можно смягчить в /settings. Новое пришлю, как только найду.")
    # Not «add niches»: a profile holds one, and a second profile is Pro's.
    return (f"{lead} Это нормально: заказы и вакансии приходят волнами, новое пришлю, как "
            "только найду. Если и дальше будет тихо - смягчи фильтры или выбери другие "
            "направления в /settings.")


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
    "boards": ("📋", "Доски вакансий"),
    LINKEDIN: ("🟦", "LinkedIn"),
    "mail": ("📬", "Форумы"),
}

ME_HEAD = "📊 <b>Твоя статистика</b>"
# The feed's state, when it is off: the screen's first line under the head.
ME_OFF = {
    PAUSED_STATE: f"{STATUS_PAUSED}. Включи её кнопкой ниже или командой /resume.",
    STOPPED_STATE: f"{STATUS_STOPPED}. Включи её кнопкой ниже или командой /resume.",
}
ME_EMPTY = ("Карточек пока не было: пришлю, как только найду заказ или вакансию "
            "под твои настройки. Поменять их - /settings.")
# The same with the feed off: no promise of what is not coming.
ME_EMPTY_OFF = "Карточек пока не было."
# From how many cards a share of them is said: «1 из 3 - 33%» is no rate.
ME_SHARE_FROM = 20
# To someone who got cards and never pressed «Отписал»: what the button is for.
ME_NO_MARKS = (f"Нажимай «{PITCH_BUTTON}» под карточкой, когда откликнешься, - "
               "и здесь появится счёт твоих откликов.")
# Under the niches, when they add up to more than the cards.
ME_OVERLAP = "<i>Карточка может быть сразу в двух нишах, поэтому в сумме их больше.</i>"
KEPT_ASK = f"Смягчить фильтры - кнопка «{SETTINGS}» ниже."


def me_html(spans: list[tuple[int, dict[str, int]]], kept: dict[str, int] | None = None,
            settings: users.Settings | None = None, state: str = ON) -> str:
    """/me: for each (days, numbers) - store.user_numbers over those days -
    the cards that came and the user's own «отклики», a line a range; the
    last week by section, niche and place; then what the user's filters kept
    from them over the last KEPT_DAYS (`kept`, match.why_not's reasons
    counted; `settings` names the thresholds). `state` is the feed's
    (feed_state): said first when it is off. HTML."""
    lines = [ME_HEAD]
    if off := ME_OFF.get(state):
        lines.append(off)
    if any(numbers.get("cards") for _, numbers in spans):
        lines += numbers_lines(spans)
        if not any(numbers.get("pitched") for _, numbers in spans):
            lines += ["", ME_NO_MARKS]
    else:
        lines += ["", ME_EMPTY_OFF if off else ME_EMPTY]
    if held := kept_lines(kept or {}, settings):
        lines += ["", *held, KEPT_ASK]
    if beyond := beyond_line(kept or {}):
        lines += ["", beyond]
    return "\n".join(lines)


def numbers_lines(spans: list[tuple[int, dict[str, int]]]) -> list[str]:
    """A user's own numbers: a line a range, then one range - the week, or
    the month when the week had nothing - by section, niche and place. A
    wider range that says no more than the one before it - the month of
    someone who came this week - is left out."""
    lines = ["", "<b>Карточек пришло</b>"]
    last: dict[str, int] | None = None
    for days, numbers in spans:
        if numbers == last:
            continue
        cards, pitched = numbers.get("cards", 0), numbers.get("pitched", 0)
        lines.append(f"{_span_title(days)}: <b>{cards}</b>{_marked(cards, pitched)}")
        last = None if days == ME_TODAY else numbers
    for days, numbers in spans:
        if days in ME_DAYS and numbers.get("cards"):
            return lines + ["", *_breakdown(days, numbers)]
    return lines


def _span_title(days: int) -> str:
    if days == ME_TODAY:
        return "Сегодня"
    if days == ME_ALL:
        return "За всё время"
    return f"За {days} {plural(days, 'день', 'дня', 'дней')}"


def _marked(cards: int, pitched: int) -> str:
    """« · 📨 Отклики: 5 (21%)»: the presses of «Отписал» - nothing when
    there were none - and their share of the cards when there are enough
    cards for one. A mark counts on the day of the tap, so a range can hold
    more marks than cards; no share is said of that."""
    if not pitched:
        return ""
    share = (f" ({round(100 * pitched / cards)}%)"
             if pitched <= cards and cards >= ME_SHARE_FROM else "")
    return f" · 📨 Отклики: {pitched}{share}"


def _breakdown(days: int, numbers: dict[str, int]) -> list[str]:
    """One range's cards by section - each with its own marks - by niche and
    by where they came from."""
    lines = [f"<b>Что пришло {_span_title(days).lower()}</b>"]
    sections = [f"{icon} {name} {numbers[f'cards:{key}']}"
                + (f" (📨 {marks})" if (marks := numbers.get(f"pitched:{key}")) else "")
                for key, (icon, name, _) in SECTIONS.items() if numbers.get(f"cards:{key}")]
    if sections:
        lines.append(" · ".join(sections))
    found = [(f"{n.icon} {n.label}", numbers[f"cards:niche:{n.key}"])
             for n in catalog.CATALOG if numbers.get(f"cards:niche:{n.key}")]
    if found:
        lines.append("Ниши: " + " · ".join(f"{name} {count}" for name, count in found))
        if sum(count for _, count in found) > numbers.get("cards", 0):
            lines.append(ME_OVERLAP)
    places = [f"{icon} {name} {numbers[f'cards:src:{key}']}"
              for key, (icon, name) in PLACES.items() if numbers.get(f"cards:src:{key}")]
    if places:
        lines.append("Откуда: " + " · ".join(places))
    return lines


def beyond_line(kept: dict[str, int]) -> str:
    """How many posts of the last KEPT_DAYS fit everything the user set and
    came only from a place their plan does not get (match.PLAN), and which
    plans do; empty when there were none."""
    if not (n := kept.get(PLAN, 0)):
        return ""
    paid = users.paid_places()
    return (f"За {KEPT_DAYS} {plural(KEPT_DAYS, 'день', 'дня', 'дней')} ещё {n} "
            f"{plural(n, 'карточка', 'карточки', 'карточек')} под твои настройки "
            f"{plural(n, 'была', 'были', 'было')} только на {_place_names(paid)}.\n"
            f"{closed_note(paid)} Сменить тариф - /tariff.")


def kept_lines(kept: dict[str, int], s: users.Settings | None) -> list[str]:
    """What the user's own filters kept from them (`kept`: {reason: posts},
    match.FILTERS), a line a filter under how many in all - nothing when
    they kept nothing. Each line opens with the icon of the part of
    /settings that changes it and names what is set there - unless `s` is
    None, for a user matched on several profiles, whose reasons are each
    some profile's; the country and its currency are one line, as they are
    one choice. The places left out come first, as the matching asks them
    first."""
    named = s is not None
    s = s or users.Settings()
    out_formats = ", ".join(format_name(f)[1] for f in facts.WORK_FORMATS
                            if f in s.exclude_formats)
    out_markets = ", ".join(m.label for m in users.MARKETS if s.leaves_out(m))
    out_places = ", ".join(name for key, (_, name) in PLACES.items() if key in s.exclude_places)
    rows = [
        (kept.get("place", 0), "📡 источник" + (f": {out_places}" if out_places else "")),
        (kept.get("budget", 0),
         f"💰 бюджет ниже {money(s.min_budget_usd) if named else 'порога'}"),
        (kept.get("no_budget", 0), "💰 бюджет не указан"),
        (kept.get("salary", 0),
         f"💵 зарплата ниже {money(s.min_salary_usd) + ' в месяц' if named else 'порога'}"),
        (kept.get("no_salary", 0), "💵 зарплата не указана"),
        (kept.get("format", 0), "🏠 формат работы" + (f": {out_formats}" if out_formats else "")),
        (kept.get("country", 0) + kept.get("currency", 0),
         "🌍 страна или её валюта" + (f": {out_markets}" if out_markets else "")),
        (kept.get("only_from", 0), "🛂 только для других регионов"
         + (f" (твой - {home.label})" if (home := users.region(s.home_region)) else "")),
    ]
    total = sum(n for n, _ in rows)
    if not total:
        return []
    week = f"{KEPT_DAYS} {plural(KEPT_DAYS, 'день', 'дня', 'дней')}"
    return [f"🔎 <b>За {week} фильтры скрыли {total} "
            f"{plural(total, 'карточку', 'карточки', 'карточек')}:</b>",
            *(f"{label} - {n}" for n, label in rows if n)]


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
# count it (store.user_stats): every time, so one user can be in two, and one
# who paused twice is two - named as acts, not as people.
USER_MOVES = (
    ("user:paused", "⏸ пауза"),
    ("user:stopped", "⏹ стоп"),
    ("user:unreachable", "📵 блок бота"),
    ("user:resumed", "▶️ вернули ленту"),
)
# The steps of the setup, as the owner's funnel names them (users.STEPS, in
# its order).
SETUP_STEPS = ("/start", "разделы", "ниши", "направления", "сводка", "готово")
# How many of the newest users /users lists, and how many /users топ.
LATEST_USERS = 10
TOP_USERS = 10
# How many quiet users /users тихие names before it says how many more.
QUIET_USERS = 30
USERS_USAGE = ("Так: /users - все пользователи; /users тихие - у кого лента включена, "
               "а карточек нет; /users топ - отклики и карточки за неделю; /users все - "
               "список всех.")
# The days /users calls "this week", today included, as /me's first range.
WEEK = ME_DAYS[0]


def _when(at: float, year: bool = False) -> str:
    """dd.mm HH:MM in RECAP_TZ, the bot's clock, with the year if asked."""
    if not at:
        return "-"
    return f"{datetime.fromtimestamp(at, config.tz()):{'%d.%m.%Y %H:%M' if year else '%d.%m %H:%M'}}"


def who(user: users.User) -> str:
    """«Анна @anna» - the name Telegram last showed and the username; a
    group, by its title. HTML."""
    if user.group:
        return f"группа {_title(user)}"
    name = html.escape(user.name or "без имени")
    return f"{name} @{html.escape(user.username)}" if user.username else name


def state(user: users.User) -> str:
    """Where a user stands, in a few words: every flag that keeps cards from
    them, or that they get them."""
    found = [label for on, label in (
        (user.banned, "🚫 в бане"), (not user.reachable, "📵 бот заблокирован"),
        (user.stopped, "⏹ лента остановлена"), (user.paused, "⏸ на паузе"),
        (not user.set_up, "⏳ лента не настроена")) if on]
    # The words the user's own menu says it in: a feed that is on may still
    # have brought nothing, which «получает карточки» would deny.
    return " · ".join(found) or "🟢 лента включена"


def user_link(user: users.User) -> str:
    """«/user_123»: the command that opens this user, to tap in a list - an
    id to copy and type after /user is three steps on a phone."""
    return f"/user_{user.id}"


def stopped_at(user: users.User) -> str:
    """Where in the setup someone who has not finished it is, for /user: the
    furthest step they saw, as the funnel of /stats names it. Nothing for one
    who has finished, or who only pressed /start - or came before the steps
    were counted. No verdict in it: they may be on that screen right now."""
    if user.set_up or not 0 < user.reached < len(SETUP_STEPS):
        return ""
    return f"Настройка не закончена: последний шаг - «{SETUP_STEPS[user.reached]}»"


def _filter_lines(filters: dict[str, dict]) -> list[str]:
    """How the users who get cards set their filters, a line a filter: how
    many chose each threshold, how many hide what names no pay, the formats
    and the countries left out. Only the lines that have a number."""
    lines = []
    for key, icon, name, button, unnamed in (
            ("budget", "💰", "Бюджет", budget_button, "без бюджета"),
            ("salary", "💵", "Зарплата", salary_button, "без зарплаты")):
        chosen = filters.get(key) or {}
        parts = [f"{f'от {money(amount)}' if amount else button(amount).lower()} "
                 f"{chosen[amount]}" for amount in sorted(chosen)]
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
    if out := filters.get("regions"):
        lines.append("🛂 Регион: " + " · ".join(
            f"{r.label} {out[r.key]}" for r in users.REGIONS if out.get(r.key)))
    if out := filters.get("places"):
        lines.append("📡 Исключили источники: " + " · ".join(
            f"{name} {out[key]}" for key, (_, name) in PLACES.items() if out.get(key)))
    return lines


def users_html(counts: dict[str, int], today: dict[str, int],
               sections: dict[str, int], niches: dict[str, int],
               latest: list[users.User], filters: dict[str, dict] | None = None,
               groups: dict[str, int] | None = None) -> str:
    """/users: how many there are and came (`counts`, the week's
    store.user_counts; `today`, today's), who was sent a card and who came
    to the bot themselves, in which state; the groups on Team, a line of
    their own (`groups`, the week's store.group_counts); what the users whose
    feed is on chose (`sections`, `niches`: how many chose each) and how they
    set their filters (`filters`, telegram._spread); the newest of them, each
    with the command that opens them."""
    c = counts
    lines = [
        "👥 <b>Пользователи</b>", "",
        (f"Всего <b>{c['total']}</b>: настроили ленту {c['set_up']}, "
         f"не настроили {c['total'] - c['set_up']}"),
        (f"Новых: сегодня {today['new']}, за {WEEK} {plural(WEEK, 'день', 'дня', 'дней')} "
         f"{c['new']} (настроили {c['new_set_up']})"),
        (f"За {WEEK} {plural(WEEK, 'день', 'дня', 'дней')}: карточка пришла {c['got_cards']} · "
         f"сами заходили {c['used']} (писали или нажимали кнопку)"),
        f"🟢 Лента включена: {c['gets_cards']}",
        " · ".join(f"{label} {c[key]}" for key, label in USER_STATES),
        *([groups_line(groups, f"за {WEEK} {plural(WEEK, 'день', 'дня', 'дней')}")]
          if groups and (groups["total"] or groups["waiting"]) else []),
        "", "<b>Что выбрали</b> те, у кого лента включена:",
    ]
    if c["gets_cards"]:
        lines.append(" · ".join(f"{icon} {name} {sections.get(key, 0)}"
                                for key, (icon, name, _) in SECTIONS.items()))
        lines.append(" · ".join(f"{n.icon} {n.label} {niches.get(n.key, 0)}"
                                for n in catalog.CATALOG))
        lines += _filter_lines(filters or {})
    else:
        lines.append("пока ни у кого.")
    lines += ["", f"<b>Последние {len(latest)}</b>" if latest else "<b>Пока никого</b>"]
    lines += [f"• {who(u)} · {user_link(u)} · {_when(u.joined)} · {state(u)}" for u in latest]
    if latest:
        lines += ["", "Подробно о ком-то - нажми /user_… в строке, или /user @username",
                  "Ещё: /users все · /users тихие · /users топ"]
    return "\n".join(lines)


def all_users_html(people: list[users.User]) -> str:
    """/users все: every user, newest first, as /users lists its newest."""
    if not people:
        return "<b>Пока никого</b>"
    return "\n".join([f"👥 <b>Все пользователи - {len(people)}</b>", ""] + [
        f"• {who(u)} · {user_link(u)} · {_when(u.joined)} · {state(u)}" for u in people])


def groups_line(g: dict[str, int], span: str) -> str:
    """The groups on Team, in one line of HTML: /users's."""
    return f"👥 <b>Группы</b>: {groups_summary(g, span)}"


def groups_summary(g: dict[str, int], span: str) -> str:
    """The groups on Team (store.group_counts), plain: how many, whose feed
    goes there, the ones the bot was removed from or may not write in, paid
    and not added yet; over `span`, what happened to them (group_moves)."""
    parts = [f"всего {g['total']}", f"лента идёт {g['active']}"]
    if g["gone"]:
        parts.append(f"бота убрали или нельзя писать {g['gone']}")
    if g["waiting"]:
        parts.append(f"оплачены, бот не добавлен {g['waiting']}")
    return f"{' · '.join(parts)}; {span}: {group_moves(g)}"


# What happened to the groups over a span (store.group_counts), in its order.
GROUP_MOVES = (("cards", "карточек"), ("took", "«Беру»"), ("bound", "подключили"),
               ("removed", "бота убрали"), ("muted", "запретили писать"), ("back", "вернули"),
               ("moved", "стали супергруппой"))


def group_moves(g: dict[str, int]) -> str:
    """The cards and «Беру» always; a group bound, the bot removed, muted or
    let back when it happened."""
    return " · ".join(f"{label} {g.get(key, 0)}" for key, label in GROUP_MOVES
                      if key in ("cards", "took") or g.get(key))


def quiet_html(people: list[users.User]) -> str:
    """/users тихие: whose feed is on, who has been here longer than a week,
    and who was sent nothing in it."""
    days = f"{WEEK} {plural(WEEK, 'день', 'дня', 'дней')}"
    if not people:
        return (f"🔇 <b>Тихих нет</b>: у всех, кто с нами дольше {days} и у кого лента "
                f"включена, за {days} была хотя бы одна карточка.")
    lines = [f"🔇 <b>Без карточек {days} - {len(people)}</b>",
             "С нами дольше недели, лента сейчас включена, а карточек не было. Обычно "
             "настройки у́же, чем то, что публикуют; реже человек только что снял паузу - "
             "её бот не помнит. Что не подошло под их настройки - по ссылке в строке.", ""]
    lines += [f"• {who(u)} · {user_link(u)} · с {_when(u.joined)}"
              for u in people[:QUIET_USERS]]
    if len(people) > QUIET_USERS:
        lines.append(f"…и ещё {len(people) - QUIET_USERS}")
    return "\n".join(lines)


def top_html(rows: list[tuple[users.User, int, int]]) -> str:
    """/users топ: who pressed «Отписал» most this week, and the cards each
    was sent - by the cards alone, and said so, when nobody pressed it."""
    days = f"{WEEK} {plural(WEEK, 'день', 'дня', 'дней')}"
    if not rows:
        return f"🏆 За {days} карточек никому не приходило."
    lines = [f"🏆 <b>Отклики и карточки за {days}</b>", ""]
    if not any(marks for _, _, marks in rows):
        lines.insert(1, "Никто не отмечал «Отписал» - по числу карточек:")
    lines += [f"{i}. {who(u)} · {user_link(u)} · 📨 {marks} · "
              f"{cards} {plural(cards, 'карточка', 'карточки', 'карточек')}"
              for i, (u, cards, marks) in enumerate(rows, 1)]
    return "\n".join(lines)


# What of the last KEPT_DAYS' posts would or would not have gone to a user,
# beside what their filters kept back (match.why_not, counted by
# account.own_numbers): the ones that fit, and the ones of a section or a
# niche they did not choose.
FITS = "fits"


def reach_line(kept: dict[str, int]) -> str:
    """For /user alone: of the last days' posts, how many fit this user's
    settings as they are now, how many are of a section or a niche they did
    not choose, how many a filter of theirs kept back and how many came from
    a place their plan does not get - the first thing to read when someone
    says nothing comes and no filter is to blame."""
    filtered = sum(n for key, n in kept.items()
                   if key not in (FITS, "section", "niche", PLAN))
    beyond = f" · не их тариф {kept[PLAN]}" if kept.get(PLAN) else ""
    week = f"{KEPT_DAYS} {plural(KEPT_DAYS, 'день', 'дня', 'дней')}"
    return (f"Посты за {week} против нынешних настроек: подошло бы {kept.get(FITS, 0)} · "
            f"не их раздел или ниша {kept.get('section', 0) + kept.get('niche', 0)} · "
            f"отсеяли фильтры {filtered}{beyond}")


# The invoices /user lists, the newest first; /invoice shows any one whole.
USER_INVOICES = 5
# An invoice's status (store's `payments.status`), in /user and /invoice.
_INVOICE_STATUS = {"open": "открыт", "paid": "оплачен", "expired": "истёк",
                   "failed": "не засчитан", "refunded": "возвращён"}
INVOICE_USAGE = ("Так: /invoice номер - счёт по номеру, который называет плательщик "
                 "(«счёт №17»): кто, за что, статус и как найти его в кабинете Heleket. "
                 "Последние счета человека - в /user.")


def _plan_from(source: tuple[str, int | None]) -> str:
    """Where a person's plan came from (store.plan_source), for /user."""
    kind, payment_id = source
    return {"trial": "пробный", "given": "выдан через /plan",
            "paid": f"оплачен, счёт #{payment_id}"}.get(kind, "")


def _invoice_status(row: sqlite3.Row) -> str:
    """«истёк (cancel)»: the status, and for one closed unpaid the
    provider's last word on it."""
    status = _INVOICE_STATUS.get(row["status"], html.escape(row["status"]))
    detail = row["detail"] if row["status"] in ("expired", "failed", "refunded") else None
    detail = _STARS_WHY.get(detail, detail) if detail and row["stars"] else detail
    return f"{status} ({html.escape(detail[:40])})" if detail else status


def _invoice_what(row: sqlite3.Row, group: users.User | None) -> str:
    """«Pro на 12 месяцев, $200», and for a group's plan the group: by its
    name, or one not added yet - or one no longer the payer's, erased or
    taken over by another's link."""
    where = ""
    if users.allows(row["plan"]).group:
        where = (f", группа {_title(group)}" if group and group.name else
                 ", новая группа" if group or row["group_id"] is None else
                 ", группа, уже не его")
    paid = (f"{stars_sum(row['stars'])} ({money(row['usd'])})" if row["stars"]
            else money(row["usd"]))
    return f"{plan_name(row['plan'])} {_for_term(row['months'])}, {paid}{where}"


def invoices_lines(rows: list[sqlite3.Row], count: int,
                   groups: list[users.User] = ()) -> list[str]:
    """/user's invoices: a line each, the newest first - number, plan and
    term, sum, status, when it was opened - and how many there are in all."""
    if not rows:
        return []
    by_id = {g.group: g for g in groups}
    more = f" (последние {len(rows)} из {count})" if count > len(rows) else ""
    return ["", f"<b>Счета</b>{more}", *(
        f"• #{r['id']} {_invoice_what(r, by_id.get(r['group_id']))} - {_invoice_status(r)}"
        f" · {_when(r['at'], year=True)}" for r in rows),
        "Счёт целиком - /invoice номер"]


def invoice_html(row: sqlite3.Row, payer: users.User | None, group: users.User | None,
                 order_id: str) -> str:
    """/invoice: one invoice whole - who paid, for what, the status with the
    provider's last word, when it was opened and closed, and what Heleket's
    cabinet finds it by. Not the page it is paid on, which can show the
    payer's wallet."""
    payer_id = row["user_id"]
    who_paid = (f"{who(payer)} · <code>{payer_id}</code> · /user_{payer_id}" if payer
                else f"<code>{payer_id}</code> - записи о нём в боте нет: стёрт через /forget")
    closed = {"paid": "оплачен", "open": ""}.get(row["status"], "закрыт")
    lines = [
        f"🧾 <b>Счёт #{row['id']}</b> - {_INVOICE_STATUS.get(row['status'], row['status'])}",
        f"Плательщик: {who_paid}",
        f"За что: {_invoice_what(row, group)}"
        + (f" · <code>{group.id}</code>" if group and group.id else ""),
        f"Открыт: {_when(row['at'], year=True)}"
        + (f" · {closed}: {_when(row['done'], year=True)}" if closed and row["done"] else ""),
    ]
    if row["promo"]:
        lines.append(f"Промокод: {row['promo']}")
    if row["detail"]:
        lines.append(f"Последний ответ: <code>{html.escape(row['detail'][:300])}</code>")
    if str(row["invoice"] or "").startswith("stub-"):
        lines.append("Тестовый счёт: без Heleket, оплачивается кнопкой админа.")
    elif row["stars"]:
        lines.append(f"В Telegram Stars: payload <code>{html.escape(order_id)}</code>"
                     + (f" · платёж <code>{html.escape(row['charge'])}</code>" if row["charge"]
                        else " · не оплачен"))
        if row["charge"] and row["status"] != "refunded":
            lines.append(f"Вернуть звёзды - /refund {row['id']}")
    else:
        lines.append(f"В кабинете Heleket: заказ <code>{html.escape(order_id)}</code>"
                     + (f" · uuid <code>{html.escape(row['invoice'])}</code>" if row["invoice"]
                        else " · uuid не записан, Heleket знает счёт по номеру заказа"))
    return "\n".join(lines)


def invoice_not_found(ref: str) -> str:
    return f"Счёта #{html.escape(ref[:20])} нет. Номера счетов человека - в /user."


def user_html(user: users.User, spans: list[tuple[int, dict[str, int]]],
              kept: dict[str, int] | None = None, admin: bool = False,
              places: bool = True, groups: list[users.User] = (),
              source: tuple[str, int | None] = ("", None),
              invoices: tuple[list[sqlite3.Row], int] = ((), 0)) -> str:
    """/user: who they are, where they stand, their plan and where it came
    from (`source`, store.plan_source), since when and when last, the groups
    they pay Team for (`groups`), their last invoices and how many in all
    (`invoices`), their settings - the places left out only where `places`
    are a choice, as their own /settings has them - and their own numbers
    over `spans` and what their filters kept from them (`kept`) - what /me
    shows them."""
    marks = (["👑 админ"] if admin else []) + (["🗂 из старой ленты"] if user.legacy else [])
    if came := _plan_from(source):
        marks.insert(0, came)
    lines = [
        f"👤 <b>{who(user)}</b> · <code>{user.id}</code>",
        state(user),
        f"План: <b>{html.escape(user.plan)}</b>{_plan_term(user)}"
        + (" · " + " · ".join(marks) if marks else ""),
        f"С нами с {_when(user.joined, year=True)} · последний раз {_when(user.active)}",
        *(["", "<b>Группы (Team)</b>"] + [
            f"• {_title(g)} · <code>{g.id or '-'}</code> · <b>{html.escape(g.plan)}</b>"
            f"{_plan_term(g)} · {group_state(g, short=True)}" for g in groups]
          if groups else []),
        *invoices_lines(*invoices, groups),
        "", "<b>Настройки</b>",
        *([user_summary(user, places)] if len(user.every_profile) == 1 else
          [f"{line}\n{summary(s, *_applies(user.view(pid) or user), places)}"
           for (pid, s), line in zip(user.every_profile, profiles_lines(user), strict=True)]),
    ]
    if stopped := stopped_at(user):
        lines.insert(2, stopped)
    if not user.set_up:
        # No feed yet: nothing came, and nothing was kept from it.
        return "\n".join(lines)
    lines += numbers_lines(spans)
    lines += ["", reach_line(kept or {})]
    one = user.settings if len(user.active_profiles) == 1 else None
    if held := kept_lines(kept or {}, one):
        lines += held
    return "\n".join(lines)


def user_usage(command: str) -> str:
    return f"Укажи пользователя: /{command} id или /{command} @username - их видно в /users."


def user_not_found(ref: str) -> str:
    return (f"Не нашёл пользователя «{html.escape(ref[:64])}». Подойдёт id или @username - "
            "их видно в /users. Пользователь - тот, кто нажимал /start.")


def ban_admin(user: users.User) -> str:
    return (f"{who(user)} - админ (ADMIN_IDS), его не забанить: бан на админов не действует, "
            "чтобы владелец не мог закрыть бот сам от себя.")


def banned(user: users.User, dropped: int) -> str:
    return (f"🚫 {who(user)} в бане: карточки и рассылки больше не приходят, на всё, что "
            "человек напишет или нажмёт, бот отвечает «Доступ к боту закрыт»."
            + (f" Убрано из очереди: {dropped}." if dropped else "")
            + f"\nСнять - /unban {user.id}")


def already_banned(user: users.User) -> str:
    return f"{who(user)} уже в бане. Снять - /unban {user.id}"


def unbanned(user: users.User) -> str:
    return (f"✅ Бан с {who(user)} снят: бот снова отвечает, карточки - по настройкам "
            "с ближайшего заказа.")


def not_banned(user: users.User) -> str:
    return f"{who(user)} не в бане."


# /forget: one person's data erased on their request (store.forget). The
# confirmation names them, so that the admin sees it is the right person; what
# replaces it after the tap says the id alone, so the admin's chat keeps no name.
FORGET_BUTTON = "🗑 Стереть"
FORGET_CANCEL = "Отмена"
FORGET_CANCELLED = "Отменено: ничего не стёрто."
FORGET_ADMINS = "Стирать данные может только админ."
# What goes, as store.footprint counts it: (key, what it is, what it means).
_FORGET_GOES = (
    ("profiles", "профили настроек", ""),
    ("days", "его цифры по дням", "/me, /users, /stats и когорты его больше не считают"),
    ("marks", "отметки «Отписал»", ""),
    ("deliveries", "записи о присланных ему карточках", ""),
    ("outbox", "сообщения ему в очереди", ""),
    ("takes", "его «Беру» в группах", "эти карточки там снова свободны"),
    ("groups", "его группы", "тариф Team кончился или бота туда ещё не добавили; с их "
               "настройками, цифрами и очередью"),
)


def forget_admin(user_id: int) -> str:
    return (f"<code>{user_id}</code> - админ (ADMIN_IDS), его не стираю: его записи в боте - "
            "работа команды. Сначала убери его из ADMIN_IDS.")


def forget_nothing(user_id: int) -> str:
    return f"Про <code>{user_id}</code> ничего не хранится - стирать нечего."


def forget_running(user_id: int, running: list[users.User]) -> str:
    """/forget refused: they pay for a Team group whose feed goes to a chat,
    which other people read."""
    return "\n".join([
        f"Не стираю <code>{user_id}</code>: он платит за группу на Team, её лента идёт в чат, "
        "и её читают другие. Сначала заверши её тариф - лента группы остановится:",
        *(f"• {_title(g)}{_plan_term(g)} - /plan {g.id} free" for g in running),
        f"Потом снова /forget {user_id}.",
    ])


def forget_preview(user: users.User | None, user_id: int, found: dict[str, int],
                   source: tuple[str, int | None] = ("", None)) -> str:
    """/forget's confirmation: whom, what goes and what stays
    (store.footprint) - a plan running among what goes, until when and where
    it came from (`source`, store.plan_source), since a paid one goes too."""
    head = f"{who(user)} · " if user else ""
    gone = []
    if found["user"]:
        gone.append("имя, @username, настройки и когда заходил; запись с id и баном останется, "
                    f"иначе с /start он вернулся бы новым, с пробным {plan_name(users.TRIAL_PLAN)}"
                    if found["banned"]
                    else "запись пользователя: имя, @username, язык, план, когда пришёл и заходил")
        if user and not found["banned"] and users.ends(user.plan):
            came = _plan_from(source)
            gone.append(f"тариф <b>{plan_name(user.plan)}</b>{_plan_term(user)}"
                        + (f", {came}" if came else "") + " - уйдёт вместе с записью: если он "
                        "вернётся, начнёт как новый пользователь")
    gone += [f"{label}: {found[key]}" + (f" - {about}" if about else "")
             for key, label, about in _FORGET_GOES if found[key]]
    if found["legacy"]:
        gone.append("его строка в списке подписчиков старой ленты")
    kept = []
    if found["payments"]:
        kept.append(f"платежи: {found['payments']}"
                    + (f", из них оплачено: {found['paid']}" if found["paid"] else "")
                    + " - для учёта, только по id: план, срок, сумма, номер счёта, статус и даты"
                    + ("; ссылка на страницу оплаты сотрётся" if found["links"] else ""))
    if found["open"]:
        kept.append(f"открытый счёт: {found['open']} - закроется; если по нему всё же "
                    "заплатят, придёт тревога с его номером")
    kept.append("счётчики /stats по источникам и действиям - в них нет, кто это был")
    return "\n".join([
        f"🗑 <b>Стереть данные</b> {head}<code>{user_id}</code>?", "",
        *(["<b>Сотру</b>", *(f"• {line}" for line in gone), ""] if gone else []),
        "<b>Оставлю</b>", *(f"• {line}" for line in kept), "",
        "Не трогаю посты, которые он сам писал в читаемых чатах: они уходят сами, со сроком "
        "заказов и журнала. Карточки в его чате удаляет только он.",
    ])


def forget_stale(user_id: int) -> str:
    """/forget's «Стереть» on a preview that no longer holds: the person
    came back, paid, was banned or lost a group since it was drawn."""
    return (f"Ничего не стёрто: с этого предпросмотра у <code>{user_id}</code> изменились "
            "запись, тариф, платежи, группы или бан. Посмотри, что есть сейчас, - "
            f"/forget {user_id}")


def forget_done(user_id: int, done: dict[str, int]) -> str:
    """What /forget erased (store.forget), by the id alone."""
    parts = [f"{label}: {done[key]}" for key, label, _ in _FORGET_GOES if done[key]]
    lines = [f"🗑 Данные <code>{user_id}</code> стёрты.", *([" · ".join(parts)] if parts else [])]
    if done["banned"]:
        lines.append("Бан держится: осталась запись с id, без имени и настроек.")
    if done["payments"]:
        lines.append(f"Платежи ({done['payments']}) оставлены для учёта, без ссылки на оплату.")
    return "\n".join(lines)


PLAN_USAGE = ("Так: /plan id или @username - какой план сейчас; /plan id план [дней] - "
              "сменить, на столько дней или без срока. Группе - по её chat id (число с "
              "минусом, видно в /user владельца): /plan -100… team 30. Человеку team - "
              "новая группа: /plan @username team, ссылка на неё уйдёт владельцу в личку.")


def group_not_found(ref: str) -> str:
    return (f"Не нашёл группу с chat id «{html.escape(ref[:32])}». Он виден в /user "
            "владельца; группа, куда бота ещё не добавили, его не имеет.")


def plan_wrong_kind(target: users.User) -> str:
    """/plan with a person's plan for a group."""
    return "Группе подходит только групповой план: " + ", ".join(
        p for p in users.plans() if users.allows(p).group) + f" - или {users.DEFAULT_PLAN}."


def group_given(group: users.User, owner: users.User) -> str:
    """/plan with a group's plan for a person: the new group made."""
    until = f"до {_day(group.paid_until)}" if group.paid_until else "без срока"
    return (f"Новая группа {plan_name(group.plan)} для {who(owner)}, {until}. Ссылку, "
            "которая добавит меня в группу, отправил владельцу в личку; chat id будет в /user, "
            "когда добавит.")


def plans_line() -> str:
    return "Планы: " + ", ".join(users.plans()) + "."


def _plan_term(user: users.User) -> str:
    if user.paid_until is None:
        return ", без срока" if users.ends(user.plan) else ""
    # A plan bought on the trial, waiting for its end (users.waits).
    then = (f", потом <b>{html.escape(user.next_plan)}</b> до "
            f"{_when(user.paid_until + user.next_term, year=True)}" if user.next_plan else "")
    return f" до {_when(user.paid_until, year=True)}{then}"


def plan_shown(user: users.User) -> str:
    return f"План {who(user)}: <b>{html.escape(user.plan)}</b>{_plan_term(user)}. {plans_line()}"


def plan_unknown(plan: str) -> str:
    return f"Плана «{html.escape(plan[:32])}» нет. {plans_line()}"


PLAN_DAYS = "Срок - число дней от 1 до 3650, например /plan 123 pro 30."


def plan_set(user: users.User, changed: bool) -> str:
    """`user` as they are after /plan."""
    if not changed:
        return f"У {who(user)} и так план <b>{html.escape(user.plan)}</b>{_plan_term(user)}."
    return f"✅ План {who(user)}: <b>{html.escape(user.plan)}</b>{_plan_term(user)}."


def promo_usage() -> str:
    """How /promo is typed, with the clock its end is read by."""
    return ("Так: /promo код процент сколько-людей до-какого - создать или поменять, например "
            "<code>/promo XMAS50 50 100 31.12.2026 23:59</code>. Время - по часам бота, "
            f"сейчас {_clock(time.time(), MSK)}. /promo код стоп - остановить.\n\n"
            "Скидка - на одну покупку любого тарифа. Место занимает оплата или открытый счёт, "
            "а не ввод кода. Код - от 3 до 32 букв и цифр, процент - от 1 до 99.")


PROMO_PAST = "Это время уже прошло: "


def _promo_end(code: users.PromoCode) -> str:
    """«до 31.12.2026 23:59 МСК, осталось 7 д. 2 ч.», or that it has gone by."""
    end = f"{_day(code.until)} {_clock(code.until, MSK)}"
    left = int(code.until - time.time())
    if left <= 0:
        return f"закончился {end}"
    days, hours, minutes = left // 86400, left % 86400 // 3600, left % 3600 // 60
    return f"до {end}, осталось " + (f"{days} д. {hours} ч." if days else f"{hours} ч. {minutes} мин.")


def promo_shown(code: users.PromoCode) -> str:
    """One promo code to the admins: its terms, and how many people are left."""
    mark = "🎁" if code.live else "⏹"
    return (f"{mark} <b>{code.code}</b>: -{code.percent}%, занято {code.taken} из {code.uses}, "
            f"{_promo_end(code)}")


def promo_list(codes: list[users.PromoCode]) -> str:
    shown = [promo_shown(c) for c in codes] or ["Промокодов пока нет."]
    return "\n".join([*shown, "", promo_usage()])


def promo_unknown(code: str) -> str:
    return f"Промокода {html.escape(code[:32])} нет. Все - /promo."


def payment_alert(user: users.User, plan: str, months: int, usd: int, payment_id: int,
                  late: bool = False, told: bool = True, stars: int | None = None,
                  promo: str | None = None) -> str:
    """To the admins: a plan paid for - in Telegram Stars, `stars` of them,
    with the promo code `promo`;
    `late`, after its invoice ran out and was closed unpaid - and whether
    its payer can be told so: not when they blocked the bot."""
    paid = f"{stars_sum(stars)} ({money(usd)})" if stars else money(usd)
    return (f"💳 Оплата: {who(user)} ({user.id}) - {plan_name(plan)} {_for_term(months)}, "
            f"{paid}{f', промокод {promo}' if promo else ''}, счёт #{payment_id}. "
            f"Теперь{_plan_term(user)} {plan_name(user.plan)}."
            + (" Платёж подтвердился уже после того, как счёт истёк: тариф выдан"
               + (", пользователю написано." if told else ".") if late else "")
            + ("" if told else " Сообщить об этом пользователю не выйдет: он заблокировал бота."))


def invoice_not_made(payment_id: int, error: str) -> str:
    """To the admins: the provider refused to make an invoice."""
    return f"⚠️ Heleket не выставил счёт #{payment_id}: {html.escape(error)}"


def stars_not_made(payment_id: int, error: str) -> str:
    """To the admins: Telegram refused to make an invoice in Stars."""
    return f"⚠️ Telegram не выставил счёт #{payment_id} в Stars: {html.escape(error[:300])}"


# Why Stars that came went back, or should have (billing._give_back): the
# code billing writes into the invoice's `detail`, and what it means.
_STARS_WHY = {
    "unknown": "счёта с таким номером в боте нет",
    "amount": "пришло не столько звёзд, сколько в счёте",
    "twice": "счёт уже был оплачен - это вторая оплата",
    "banned": "плательщик в бане",
    "gone": "плательщика больше нет в боте",
    "group": "группа, которую он продлевал, уже не его",
    "closed": "счёт уже закрыт",
}


def stars_refunded(payment_id: int | None, user_id: int, stars: int, why: str,
                   told: bool) -> str:
    """To the admins: Stars that came and bought no plan went back to their
    payer by themselves - and whether the payer was told so."""
    invoice = f"счёт #{payment_id}" if payment_id else "счёт не найден"
    return (f"↩️ Вернул {stars_sum(stars)} пользователю {user_id} ({invoice}): "
            f"{html.escape(_STARS_WHY.get(why, why))}. Тариф не выдан."
            + (" Пользователю написано." if told else ""))


def stars_not_refunded(payment_id: int | None, user_id: int, stars: int, charge: str,
                       why: str, error: str, told: bool) -> str:
    """To the admins: Stars that came and bought no plan, and Telegram would
    not take them back: by the invoice's number with /refund - or, with no
    invoice of theirs to name them, by Telegram's id of the payment."""
    head = (f"⚠️ {stars_sum(stars)} от пользователя {user_id} пришли, тариф не выдан "
            f"({html.escape(_STARS_WHY.get(why, why))}), и вернуть их не вышло: "
            f"{html.escape(error[:300])}\n")
    if payment_id and why not in ("twice", "unknown", "amount"):
        fix = (f"Верни командой /refund {payment_id} - или, если тариф ему положен, выдай "
               "его через /plan.")
    else:
        fix = ("Вернуть по номеру счёта нельзя: это не его оплата. Верни через Bot API, "
               f"refundStarPayment: user_id {user_id}, telegram_payment_charge_id "
               f"<code>{html.escape(charge)}</code>.")
    return head + fix + (" Пользователю написано, что тариф не включился и что писать в "
                         "/support с номером счёта." if told else "")


def stars_unsettled(payment_id: int, user_id: int, error: str) -> str:
    """To the admins: Telegram was told yes to an invoice in Stars, and for
    two days no payment of it could be found - its list of the bot's Stars
    would not be read, so whether they came is not known."""
    return (f"⚠️ Счёт #{payment_id} пользователя {user_id} в Stars: Telegram получил "
            "согласие на оплату, но платёж так и не пришёл, а список платежей бота не "
            f"читается: {html.escape(error[:300])}\nСчёт закрыт. Если звёзды пришли (баланс "
            "бота - в @BotFather), выдай тариф через /plan.")


def stars_stuck(payment_id: int, user_id: int, stars: int, charge: str) -> str:
    """To the admins: Stars came on an invoice, and for two days the plan
    could not be given for them - each try failed. Closed; the plan or the
    Stars are theirs to give."""
    return (f"⚠️ Счёт #{payment_id} пользователя {user_id} в Stars: {stars_sum(stars)} "
            f"пришли (платёж <code>{html.escape(charge)}</code>), но тариф за два дня так и "
            f"не включился - каждая попытка падала, причина в логах.\nСчёт закрыт. Выдай "
            f"тариф через /plan или верни звёзды: /refund {payment_id}.")


REFUND_USAGE = ("Так: /refund номер - вернуть звёзды, которыми оплачен счёт в Telegram "
                "Stars. Тариф при этом не меняется: если нужно, поправь его через /plan.")


def refund_done(row: sqlite3.Row) -> str:
    """/refund: the Stars went back. A plan they bought is left: what it was
    before cannot be told from what it is now."""
    kept = (f" Тариф, который он купил, не тронут: если нужно, поправь /plan {row['user_id']}"
            + (" (группе - /plan с id её чата)." if users.allows(row["plan"]).group else ".")
            if row["status"] == "paid" else "")
    return (f"↩️ Вернул {stars_sum(row['stars'])} по счёту #{row['id']} пользователю "
            f"{row['user_id']}.{kept}")


def refund_refused(row: sqlite3.Row) -> str:
    """/refund on an invoice there is nothing to give back for."""
    if not row["stars"]:
        return (f"Счёт #{row['id']} - в криптовалюте: вернуть оплату можно только в кабинете "
                "Heleket.")
    if row["status"] == "refunded":
        return f"Звёзды по счёту #{row['id']} уже возвращены."
    return f"Счёт #{row['id']} не оплачен - возвращать нечего."


def refund_failed(row: sqlite3.Row, error: str) -> str:
    return (f"⚠️ Telegram не вернул звёзды по счёту #{row['id']}: "
            f"{html.escape(error[:300])}")


def payments_unread(count: int, minutes: int, error: str) -> str:
    """To the admins: the invoices' statuses - the open ones', and those
    read again after they ran out - have not been read for a while: a key
    or an endpoint, since nothing settles meanwhile. `count` failed in the
    last pass that read any."""
    return (f"⚠️ Heleket уже {minutes} мин не отдаёт статус счетов (в последний раз не "
            f"прочитано: {count}): {html.escape(error[:300])}\nПока так, оплаты не "
            "засчитываются - проверь HELEKET_MERCHANT, HELEKET_KEY и кабинет Heleket. Открытый "
            "счёт, который не прочитается двое суток, закроется, и о нём придёт отдельное "
            "сообщение. Истёкшие счета перечитываются двое суток после выставления: оплату, "
            "которая подтвердится позже, ищи в кабинете Heleket.")


def payment_trouble(payment_id: int, user_id: int, status: str, told: bool = False) -> str:
    """To the admins: money moved on an invoice, and no plan came of it -
    paid, and refused by the store when its payer is gone or the group it
    renews is someone else's now - and whether the payer was told so
    (payment_trouble_notice)."""
    if status in ("paid", "paid_over"):
        return (f"⚠️ Счёт #{payment_id} пользователя {user_id} оплачен («{html.escape(status)}»), "
                "но тариф не выдан: этого пользователя больше нет, или группа, которую он "
                f"продлевал, теперь чужая. Посмотри /user {user_id} и выдай тариф через /plan "
                "(группе - /plan с id её чата) или верни оплату в кабинете Heleket."
                + (" Пользователю написано, что тариф не включился и что писать в /support с "
                   "номером счёта." if told else ""))
    return (f"⚠️ Счёт #{payment_id} пользователя {user_id}: статус «{html.escape(status)}» - "
            "тариф не продлён. Разберись в кабинете Heleket и, если надо, выдай тариф "
            "через /plan."
            + (" Пользователю написано, что тариф не включился и что писать в /support с "
               "номером счёта." if told else ""))


def payment_failed(payment_id: int, user_id: int, status: str, told: bool = False) -> str:
    """To the admins: the provider closed an invoice on an error of the
    payment, which may follow money sent - and whether the payer was told
    so (payment_failed_notice). It is read again as any invoice closed
    unpaid, and settles by itself if it turns paid."""
    return (f"⚠️ Счёт #{payment_id} пользователя {user_id} закрыт: Heleket ответил "
            f"«{html.escape(status)}» - ошибка платежа. Деньги могли уйти: проверь счёт в "
            "кабинете Heleket. Двое суток он ещё перечитывается, и если Heleket отметит его "
            "оплаченным, тариф включится сам; если нет, а деньги пришли - выдай тариф через "
            "/plan или верни оплату."
            + (" Пользователю написано, что оплата не прошла и что писать в /support с "
               "номером счёта." if told else ""))


def payment_banned(payment_id: int, user_id: int, status: str) -> str:
    """To the admins: money moved on the invoice of someone banned, and no
    plan came of it - the bot is closed to them, and so is anything it would
    say to them."""
    return (f"⚠️ Счёт #{payment_id} пользователя {user_id}, который в бане: статус "
            f"«{html.escape(status)}» - тариф не выдан, и сам он об этом не узнает: бот ему "
            "закрыт. Верни оплату в кабинете Heleket - или сними бан (/unban "
            f"{user_id}) и выдай тариф через /plan.")


# --- /broadcast ----------------------------------------------------------------

# The longest text a broadcast takes: Telegram's 4096 characters, less room
# for the preview's lines over it.
BROADCAST_CHARS = 3800
BROADCAST_USAGE = (
    "Напиши текст сразу после команды:\n/broadcast Привет! У бота новая ниша - …\n\n"
    "Жирный, курсив и ссылки сохранятся. Сначала пришлю предпросмотр, "
    "и отправлю только после «Отправить».")
BROADCAST_SEND = "📣 Отправить"
BROADCAST_CANCEL = "Отмена"
BROADCAST_CANCELLED = "Рассылка отменена - никто её не получил."
BROADCAST_NOBODY = "Отправлять некому: все остановили бота, забанены или заблокировали его."
BROADCAST_DRY = "🧪 DRY_RUN: рассылка не отправлена - что и кому ушло бы, записано в лог."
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
    return (f"📣 <b>Рассылка - предпросмотр.</b> Получат {readers}: все, кроме тех, кто "
            "остановил бота, забанен или заблокировал его, - в том числе те, кто на паузе "
            "и кто ещё не закончил настройку. Ниже - ровно то, что придёт:\n"
            f"━━━━━━━━━━\n{text}")


def broadcast_queued(broadcast_id: int, readers: int) -> str:
    return (f"📣 Рассылка #{broadcast_id} пошла: {readers} "
            f"{plural(readers, 'получатель', 'получателя', 'получателей')}. Карточки заказов "
            "идут первыми, рассылка - в промежутках. Пришлю отчёт, когда она разойдётся.")


def broadcast_report(row) -> str:
    """When a broadcast has left the queue: how many it reached, how many
    could not be sent, how many were dropped for a reader gone since."""
    lines = [f"📣 <b>Рассылка #{row['id']} разошлась</b>",
             f"✅ Доставлено: {row['sent']} из {row['queued']}"]
    if row["lost"]:
        lines.append(f"⚠️ Не доставлено: {row['lost']} - Telegram не принял, "
                     "подробности в /logs outbox")
    if row["skipped"]:
        lines.append(f"Пропущено: {row['skipped']} - с начала рассылки остановили бота, "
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
    ("settings", "настройки: разделы, ниши, фильтры"),
    ("me", "статистика: карточки и отклики"),
    ("tariff", "тариф и оплата"),
    ("pause", "пауза: карточки не приходят"),
    ("resume", "снова включить ленту"),
    ("stop", "не присылать ничего, даже новости бота"),
    ("support", "поддержка: написать человеку"),
    ("paysupport", "вопрос об оплате"),
    ("help", "что я умею"),
)
# Telegram cuts a description in its menu about here.
COMMAND_CHARS = 40
# To anyone else's command of an admin.
ADMIN_ONLY = "Эта команда только для админов. /help - что доступно всем."
# The commands a group sees in its menu.
GROUP_COMMANDS = (("settings", "кто настраивает ленту группы"),
                  ("here", "лента группы - в эту ветку"), ("help", "что я умею"))


# --- support -------------------------------------------------------------------

SUPPORT = "🛟 Поддержка"


def contacts(handles: list[str]) -> str:
    """The team's accounts in a sentence: «@a или @b»."""
    named = [f"@{h}" for h in handles]
    return " или ".join([", ".join(named[:-1]), named[-1]] if len(named) > 2 else named)


def support_button(handle: str) -> str:
    return f"Написать @{handle}"


def support_screen(handles: list[str]) -> str:
    """/support and «🛟 Поддержка» in the settings: who answers - people, by
    name - what to write about, and how to tell them from someone posing as
    them. The buttons under it open each one's chat."""
    team = "\n".join(f"@{html.escape(h)}" for h in handles)
    return (
        "<b>Поддержка</b>\n\n"
        "Команда бота:\n"
        f"{team}\n\n"
        "<b>Пиши, если</b>\n"
        "• что-то не работает или карточки не приходят\n"
        "• что-то с оплатой - назови номер счёта\n"
        "• приходит не то, что нужно\n"
        "• нужна ниша или площадка, которой здесь нет\n"
        "• есть вопрос или идея\n\n"
        "Опиши, что случилось, и приложи скриншот - так разберёмся быстрее.\n\n"
        # The bot sells plans: what tells its own invoice from a scammer's is
        # where it comes from, not that nobody asks for money.
        "<b>Это наши единственные аккаунты.</b> Платят только кнопкой в /tariff - бот "
        "сам выставляет счёт. Мы никогда не просим перевести деньги в личку и не "
        "спрашиваем пароли, коды из Telegram и доступ к аккаунту. Если кто-то пишет "
        "от нашего имени и просит такое - это мошенник, не отвечай ему."
    )


def support(handles: list[str]) -> str:
    """The line of /help that says whom to write to."""
    return (f"<p>Есть вопрос или нужна ниша, которой здесь нет? Напиши "
            f"{html.escape(contacts(handles))} - отвечает человек. Подробнее - /support.</p>")


def help_html(commands: list[str], team: list[str]) -> str:
    """/help for everyone, rich HTML: what the bot does, the two sections, the
    buttons on a card, the commands (`commands`, written out by the caller),
    and whom to write to (`team`, telegram.support_team)."""
    return (
        "<h3>🤖 Что я умею</h3>"
        f"<p>Присылаю свежие заказы и вакансии для фрилансеров: {_niche_list()}. "
        f"Читаю {READS} и отсеиваю рекламу, резюме, спам и работу без оплаты.</p>"
        "<h4>Два раздела</h4>"
        + _ul([f"<b>{icon} {name}</b> - {about}" for icon, name, about in SECTIONS.values()])
        + "<p>Что присылать, выбираешь ты - в /settings, профилями: профиль - это раздел, "
        "ниша и фильтры (минимальный бюджет и зарплата, формат работы, страны).</p>"
        "<h4>Кнопки под карточкой</h4>"
        + _ul([
            f"<b>{POST_BUTTON}</b> - заказ или вакансия там, где их опубликовали",
            (f"<b>{PITCH_BUTTON}</b> - отметка для себя, что отклик отправлен: "
             "видна только тебе, повторное нажатие её снимает"),
            (f"<b>{TAKE_BUTTON}</b> - в группе на тарифе Team: взять карточку себе; кто "
             "нажал первым, тот взял, остальные видят кто, отпустить может только он"),
        ])
        + "<h4>Команды</h4>" + _ul(commands)
        + "<p>Пауза останавливает только карточки: то, что найдётся за это время, "
        "потом не придёт. /stop - это совсем: не придут и новости бота, пока не "
        "вернёшься.</p>"
        + support(team)
        + "<h4>Тарифы</h4>"
        + _ul([f"<b>{plan_name(p)}</b> - {plan_gives(p)}"
               + (f", {cost(p)} в месяц"
                  + (" за группу" if users.allows(p).group else "")
                  if (p, 1) in users.PRICES else "")
               for p in users.PLANS])
        + f"<p>Первые {users.TRIAL_DAYS} дней - пробный {plan_name(users.TRIAL_PLAN)}, "
        f"бесплатно, потом - {plan_name(users.DEFAULT_PLAN)}. Сменить тариф - /tariff.</p>"
    )


# --- the language --------------------------------------------------------------

# The languages the bot speaks, by the code kept with a user (users.User.lang),
# each named in its own words.
LANGS = {"ru": "Русский", "en": "English"}
DEFAULT_LANG = users.DEFAULT_LANG
# Said once the language is switched to this one.
LANG_SET = "Теперь по-русски"

_lang: ContextVar[str] = ContextVar("lang", default=DEFAULT_LANG)


def language_button(now: str) -> str:
    """The button that switches the language: the other one's name, written
    its own way - whoever needs it cannot read this one."""
    return "🌐 " + next(name for code, name in LANGS.items() if code != now)


@contextmanager
def use(lang: str) -> Iterator[None]:
    """Whatever is read from this module inside is in `lang`: the language of
    whoever it is written for - the user an update came from, the reader a
    card or a notice is drawn for."""
    token = _lang.set(lang if lang in LANGS else DEFAULT_LANG)
    try:
        yield
    finally:
        _lang.reset(token)


def lang() -> str:
    """The language in use: what a card draws stage 2's words in, which are
    the payload's and not this module's (telegram.render)."""
    return _lang.get()


def switch(lang: str) -> None:
    """From here on in `lang`, for the rest of the update being answered: a
    tap that changes the language is answered in the new one. `use`, which
    the update is inside of, puts back what was before it."""
    _lang.set(lang if lang in LANGS else DEFAULT_LANG)


class _Texts(types.ModuleType):
    """This module as the rest of the bot reads it. A name the language in
    use words itself (texts_en.py) is taken from there; everything else - the
    owner's view, the numbers - from here. So no caller names a language: it
    says `texts.GREETING` inside `use(lang)`, which the dispatcher's
    middleware sets for every update. Inside this file a name is read
    straight, so a Russian screen is Russian whole."""

    def __getattribute__(self, name: str):
        if _lang.get() != DEFAULT_LANG and not name.startswith("__"):
            try:
                return getattr(_WORDS[_lang.get()], name)
            except AttributeError:
                pass
        return super().__getattribute__(name)


# Last: texts_en.py takes what needs no words of its own from this module.
from . import texts_en  # noqa: E402

_WORDS = {"en": texts_en}
sys.modules[__name__].__class__ = _Texts
