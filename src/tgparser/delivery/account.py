"""The user's side of the bot: /start and the setup it opens, /settings and
the profiles in it, /me, /tariff, /pause, /resume and /stop, the gate that
turns a banned user away, and the one invitation the old feed's subscribers
get.

**Profiles.** What a user wants is one or more profiles (core/users.py), each
a section, a niche of it and the filters. Every screen below but the menu,
the numbers and the plans is one profile's: its buttons carry the profile's
id in the mode (`e.17`), and a tap is applied to that profile — or, with no
id, to the user's first. The setup is the first profile's; /settings lists
them, opens each, adds one (`new`, then `new.<section>`, then «add») as far
as the plan allows (`users.Allows.profiles`), and deletes any but the last.

**Screens.** Setup is a walk of screens, one question each, edited in place:
the greeting, the section, the niche, its sub-niches, and a
summary with «Готово». The filters — the budget (only with orders on), the
salary and the work format (only with vacancies on), the countries and
currencies to leave out, the places a post may come from to leave out — are
no steps of it: each is answered by its
default, and the summary offers them as buttons, so the walk is three
questions long. /settings opens a menu of the same screens, each part
changed on its own; /me is one more screen, the user's own numbers, a tap
from the menu and back, and /tariff another, the plans and what they cost —
its buttons are delivery/billing.py's. Every screen is drawn by `render` from what the store
holds, so a screen always shows the current choice.

**Buttons.** Callback data is `u:<mode>[.<profile>]:<verb>:<args>` — `w` for
the setup walk, `e` for a part opened from /settings — and carries the change it makes
(a section on, a sub-niche off: what it offers, not a toggle) or the screen it
leads to. Nothing about a walk lives in memory: a tap on a screen drawn a week
and a restart ago does what it says, or, when what it says no longer applies,
brings up the screen that does. Every tap is answered, and every change is
saved the moment it is tapped; a user who has finished setup cannot tap away
their last section or niche, so what they are matched on is always whole.

**Who gets cards.** A user who has finished setup and is not paused, stopped,
banned or unreachable (`users.User.gets_cards`, `store.active_users`). Which
cards is the matching's business, in telegram._destinations.

**A group's feed** (the Team plan) is set up from the DM of its owner or of
an admin of the group, on the same profile screens: the group is a reader
like a user (`users.User.group`), and its buttons carry `g<group id>` where a
user's carry `e` — `u:g5.17:bud:300` is group 5's profile 17. Who may tap
them is asked at every tap (`may_edit`): the owner, and while the bot is in
the group, its admins as Telegram says now. «👥 Мои группы» in /settings lists
the groups a user pays for, «👥 Team для группы» in /tariff sells a new one;
an admin opens a group by the link its /settings answer carries (`/start
g<id>`). What happens in the group itself is delivery/groups.py's.

Every word on these screens is in texts.py.
"""

import json
import logging
import re
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from types import ModuleType
from typing import Any

from aiogram import BaseMiddleware, F, Router
from aiogram.enums import ButtonStyle, ChatMemberStatus, ChatType
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from ..core import config, facts, match, store, users
from ..core import niches as catalog
from ..core.config import cfg
from . import texts

log = logging.getLogger(__name__)

router = Router(name="account")

# The same ids telegram.ADMINS reads: never turned away by a ban, so the owner
# cannot lock themselves out of their own bot.
ADMINS = config.ids("ADMIN_IDS")

# `/start text_<order id>_<signature>`: the deep link an older version put on
# its cards to send the message an order was read from. Nothing answers it with
# the text any more; it is told so, and makes nobody a user.
TEXT_START = "text_"

PREFIX = "u:"
WIZARD, EDIT = "w", "e"

# Where each screen stands in the walk: going forward past a step that is not
# answered yet is refused, going back never is. "sub" is every sub-niche screen.
_RANK = {"hi": 0, "sec": 1, "nic": 2, "sub": 3, "bud": 4, "sal": 5, "fmt": 6, "mkt": 7,
         "src": 7, "sum": 8, "menu": 8, "me": 8, "prof": 8, "new": 8, "del": 8, "plan": 8,
         "groups": 8, "addgroup": 8, "done": 9, "sup": 0}
# The filters' screens, in the menu's order: each is there only for the
# sections it is about, and on a plan that has the filters. Never a step of
# the setup: opened from its summary or from /settings, always as a part.
_FILTERS = ("bud", "sal", "fmt", "mkt", "src")
# The verbs that change a filter (`apply`).
_FILTER_VERBS = ("bud", "nob", "sal", "nos", "fmt", "mkt", "src")
# The step of the setup each of its screens is, for the owner's funnel
# (users.STEPS, by index).
STEP_OF = {"hi": 0, "sec": 1, "nic": 2, "sub": 3, "sum": 4, "done": users.DONE_STEP}
# The commands counted as they are sent (`cmd:<name>`): the users' own.
_COUNTED = frozenset(name for name, _ in texts.COMMANDS)
# The screens of the setup walk alone, and the ones of a feed there is.
_WIZARD_ONLY = ("hi", "sum", "done")
_SET_UP_ONLY = ("menu", "me", "prof", "new", "del", "plan", "groups", "addgroup")
# A user's own screens, which a group's buttons never lead to.
_PERSON_ONLY = ("me", "groups", "addgroup")


async def _nothing(_: users.User) -> None:
    return None


# Called once a user finishes setup, after the screen that says so: what the
# user should see right then — the last day's posts that match them
# (telegram._sample).
after_setup: Callable[[users.User], Awaitable[None]] = _nothing


# The Telegram usernames a user writes to (telegram.support_team): the
# buttons of /support and of «🛟 Поддержка», and named to a banned user, who
# can reach neither.
support_team: Callable[[], list[str]] = lambda: []


async def _no_menu(bot: Any, user: users.User, code: str | None) -> None:
    return None


# Called when a user's language is not the one Telegram's menu shows them by
# their app's, set to `code` (telegram._own_menu): the commands' menu of their
# chat, in theirs — or none of its own again once the two are the same.
own_menu: Callable[[Any, users.User, str | None], Awaitable[None]] = _no_menu
# Whose chat has had its own menu set since the bot started: once each, on
# the first message or tap after a start, and again when they change it.
_menus: set[int] = set()


def menu_lang(code: str | None) -> str:
    """The language of the menu Telegram shows an app set to `code`
    (telegram._publish_commands): Russian for the languages users.lang_for
    answers in Russian, English for every other — and for an app that says
    none, which gets the default list."""
    base = (code or "").partition("-")[0].lower()
    return "ru" if base in users.RUSSIAN_SPEAKERS else "en"


async def _menu_once(bot: Any, user: users.User, code: str | None) -> None:
    """Their chat's own menu, when the one their app's language shows them is
    not in theirs — an older user whose app is in English, someone who chose
    the other language: once a run, on their first message or tap. Nothing
    without a bot to set it with: a message no update brought."""
    if bot is not None and user.id not in _menus and user.lang != menu_lang(code):
        _menus.add(user.id)
        await _own_menu(bot, user, code)


def words(who: Any, user: users.User | None = None) -> ModuleType:
    """The words to answer someone in: their own language once they are a
    user (`user`, read when not given), and before that the one their
    Telegram is set to — Russian for no one at all (an anonymous admin)."""
    if user is None and who is not None:
        user = store.user(who.id)
    if user is not None:
        return texts.of(user.lang)
    return texts.of(users.lang_for(getattr(who, "language_code", None)))


async def _join(who: Any, bot: Any) -> users.User:
    """store.join for whoever wrote or tapped: someone new speaks the
    language their Telegram is set to — and one whose app names none is
    spoken to in Russian under the default menu, the English one, so their
    chat gets its own (_menu_once) whichever update made them a user."""
    code = getattr(who, "language_code", None)
    user = store.join(who.id, who.full_name, who.username, users.lang_for(code))
    await _menu_once(bot, user, code)
    return user


def _every_place() -> list[str]:
    return list(texts.PLACES)


# The places a user may leave out, in texts.PLACES' order: those of the
# platforms this host reads (telegram._places). A place it does not read
# would be a button that changes nothing.
places: Callable[[], list[str]] = _every_place
# Every place a post came from, its own and its reposts' (telegram._places_of),
# which the matching is given: naming a platform is the bot's, and nothing in
# core does it.
places_of: Callable[[dict], list[str]] = lambda payload: []
# The bot's @username, which the link that adds it to a group names
# (telegram.py sets it at startup).
bot_name = ""


# --- drawing a screen --------------------------------------------------------

def _data(mode: str, *parts: object) -> str:
    return ":".join(("u", mode, *map(str, parts)))


def _edit(user: users.User) -> str:
    """The mode a button of the settings carries: `e` for a user's own, and
    `g<id>` for a group's, so the tap is applied to that group."""
    return f"g{user.group}" if user.group else EDIT


def _tag(user: users.User, mode: str) -> str:
    """The mode a button of this user's profile screen carries: with the
    profile's id, so the tap changes that one."""
    base = _edit(user) if mode == EDIT else mode
    return f"{base}.{user.profile}" if user.profile else base


def _button(text: str, mode: str, *parts: object,
            style: ButtonStyle | None = None) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=_data(mode, *parts), style=style)


# Characters of a label past which it gets a row of its own: two buttons share
# a phone's width, and a longer label is cut off with an ellipsis.
WIDE = 16


def _grid(pairs: list[tuple[str, InlineKeyboardButton]], width: int = 2
          ) -> list[list[InlineKeyboardButton]]:
    """Buttons `width` to a row, a long one on a row of its own. A short one
    waits for the next short one rather than sit alone beside nothing, so the
    order bends a little and the screen stays short. Measured on the label
    as wide as it gets (`pairs`' first: with its mark, when a tap adds one),
    so that a tap that ticks one never moves it and never cuts it short."""
    rows: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for plain, button in pairs:
        if len(plain) > WIDE:
            rows.append([button])
            continue
        row.append(button)
        if len(row) == width:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return rows


def home(user: users.User) -> str:
    """Where a part of the settings returns to: the profile's own screen
    when there are several, the menu with one, and the summary of the setup
    before it is finished."""
    if not user.set_up:
        return "sum"
    return "prof" if len(user.every_profile) > 1 else "menu"


def _budget_applies(user: users.User) -> bool:
    return user.allows.filters and "order" in user.settings.sections


def _vacancy_applies(user: users.User) -> bool:
    return user.allows.filters and "vacancy" in user.settings.sections


def _steps(user: users.User) -> list[str]:
    """The questions there are for this user, as their settings stand: a
    screen per chosen niche, and of the filters the budget only with orders
    on, the salary and the work format only with vacancies on."""
    s = user.settings
    steps = ["sec", "nic", *(f"sub.{n.key}" for n in s.chosen())]
    if _budget_applies(user):
        steps.append("bud")
    if _vacancy_applies(user):
        steps += ["sal", "fmt"]
    if user.allows.filters:
        steps.append("mkt")
        # One place or none is nothing to choose between: never all of them.
        if places_apply():
            steps.append("src")
    return steps


def _filters(user: users.User) -> list[str]:
    """The filters' screens this user has, in the menu's order."""
    steps = _steps(user)
    return [x for x in _FILTERS if x in steps]


def _walk(user: users.User, mode: str, screen: str) -> list[str]:
    """The screens `screen` is one of, in order: the setup — the greeting,
    the sections, the niches and their sub-niches, the summary — or the one
    part of the settings it belongs to."""
    subs = [x for x in _steps(user) if x.startswith("sub.")]
    if mode == WIZARD:
        return ["hi", "sec", "nic", *subs, "sum"]
    parts = (["sec"], ["nic", *subs], *([x] for x in _FILTERS))
    return next((p for p in parts if screen in p), [screen])


def _around(user: users.User, mode: str, screen: str) -> tuple[str | None, str | None]:
    """The screens «Назад» and «Дальше» lead to, within the walk."""
    walk = _walk(user, mode, screen)
    i = walk.index(screen)
    return (walk[i - 1] if i else None), (walk[i + 1] if i + 1 < len(walk) else None)


# The setup's numbered questions: three, whatever is chosen, so the heading
# never changes under the finger.
_NUMBERED = ("sec", "nic", "sub")


def _heading(mode: str, screen: str, title: str, t: ModuleType) -> str:
    key = "sub" if screen.startswith("sub.") else screen
    if mode != WIZARD or key not in _NUMBERED:
        return t.part(title)
    return t.step(_NUMBERED.index(key) + 1, len(_NUMBERED), title)


def _nav(user: users.User, mode: str, screen: str, t: ModuleType
         ) -> list[InlineKeyboardButton]:
    """The setup: «Назад» and «Дальше», the way on drawn as the main button.
    A part of the settings: «Готово» on every screen of it, back to where the
    part was opened from — the menu, or the setup's summary — and beside it
    «Назад» and the way on when the part has more screens (the niches and
    their sub-niches). A part of one screen has that «Готово» alone: «Назад»
    would lead to the same place, and a screen left only by «Назад» reads as
    if the taps were undone."""
    back, ahead = _around(user, mode, screen)
    tag = _tag(user, mode)
    row = [_button(t.BACK, tag, "go", back)] if back else []
    if mode == EDIT:
        done = t.PART_DONE if user.set_up else t.PART_TO_SUMMARY
        row.append(_button(done, tag, "go", home(user)))
    if ahead:
        label = t.TO_SUBS if mode == EDIT and screen == "nic" else t.NEXT
        row.append(_button(label, tag, "go", ahead,
                           style=ButtonStyle.PRIMARY if mode == WIZARD else None))
    return row


def _lang_button(t: ModuleType, mode: str) -> InlineKeyboardButton:
    """The other language, named in itself: a person's own, never a group's,
    which speaks its owner's."""
    other = next(lang for lang in users.LANGS if lang != t.LANG)
    return _button(t.LANG_BUTTON, mode, "lang", other)


def _switch(user: users.User, t: ModuleType) -> InlineKeyboardButton:
    """The feed's one switch, as the menu draws it: off when it is on, and on
    — the one the eye should find — when it is paused or stopped."""
    if user.paused or user.stopped:
        return _button(t.RESUME, EDIT, "pause", 0, style=ButtonStyle.SUCCESS)
    return _button(t.PAUSE, EDIT, "pause", 1)


def shortcuts(user: users.User, stats: bool = False) -> InlineKeyboardMarkup | None:
    """The buttons under an answer to a command or to a line of text, so that
    no answer is a dead end: the feed back on when it is off, and the
    settings — with the user's numbers beside them when asked. Nothing for
    someone who has not set up: what they get is the setup."""
    if not user.set_up:
        return None
    t = texts.of(user.lang)
    rows = [[_switch(user, t)]] if user.paused or user.stopped else []
    rows.append([_button(t.SETTINGS, EDIT, "go", "menu"),
                 *([_button(t.STATS, EDIT, "go", "me")] if stats else [])])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def setup_button(user: users.User | None, t: ModuleType | None = None) -> InlineKeyboardMarkup:
    """«Настроить ленту» under a line that says the feed is not set up: on to
    the summary when the questions are answered already, to the first of
    them otherwise — and for whoever the bot has not met, in the words `t`
    their Telegram's language gives (`words`)."""
    t = t or texts.of(user.lang if user else None)
    target = "sum" if user and user.settings.missing() is None else "sec"
    return InlineKeyboardMarkup(inline_keyboard=[[
        _button(t.START, WIZARD, "go", target, style=ButtonStyle.PRIMARY)]])


def support(user: users.User | None, private: bool = True, t: ModuleType | None = None
            ) -> tuple[str, InlineKeyboardMarkup]:
    """Whom to write to: the screen of /support and of «🛟 Поддержка», with a
    button that opens each one's chat — a link, so no tap of it reaches the
    bot. Under them, in the DM, the way on: the settings for someone set up,
    the setup for anyone else; nothing in a group. In the words `t` of
    whoever asked, their own by default."""
    t = t or texts.of(user.lang if user else None)
    rows = [[InlineKeyboardButton(text=t.support_button(handle), url=f"https://t.me/{handle}",
                                  style=ButtonStyle.PRIMARY)] for handle in support_team()]
    if private and user is not None and user.set_up:
        rows.append([_button(t.SETTINGS, EDIT, "go", "menu")])
    elif private:
        rows += setup_button(user, t).inline_keyboard
    return t.support_screen(support_team()), InlineKeyboardMarkup(inline_keyboard=rows)


def _summary(user: users.User, t: ModuleType) -> str:
    return t.user_summary(user, places_apply())


def places_apply() -> bool:
    """Whether the places are a choice here: more than one is read."""
    return len(places()) > 1


def own_numbers(user: users.User) -> tuple[list[tuple[int, dict[str, int]]], dict[str, int]]:
    """What /me shows a user, and /user an admin: their own numbers over each
    of texts.ME_SPANS, and what their filters kept from them over the last
    texts.KEPT_DAYS — {reason: posts} of match.FILTERS.

    The second is counted when asked, off the orders still kept, and never
    written down: every post held against every user's filters as it comes
    would be a row per user per post, to answer a question a user asks now
    and then. A post that fits their sections and niches and fails a filter
    of theirs counts once, under the first it fails; one that goes to nobody
    whatever the settings (match.deliverable) under none. Beside the
    filters' own, for the owner's /user: `texts.FITS`, the posts that fit as
    the settings stand, and match.SECTION and match.NICHE, the ones of a
    section or a niche they did not choose."""
    today = store.day()
    spans = [(days, store.user_numbers(user.id, store.day(1 - days) if days else "", today))
             for days in texts.ME_SPANS]
    kept: Counter[str] = Counter()
    for row in store.orders_since(time.time() - texts.KEPT_DAYS * 86400):
        payload = json.loads(row["payload"])
        if not match.deliverable(payload):
            continue
        reason = match.why_not_user(user, payload, places_of(payload), places())
        kept[reason or texts.FITS] += 1
    return spans, dict(kept)


def render(user: users.User, mode: str, screen: str, lang: str | None = None
           ) -> tuple[str, InlineKeyboardMarkup]:
    """One screen as it stands for this user — or group: its text and its
    buttons, in the language of whoever reads it: the user's own, or for a
    group's screen `lang`, that of the owner or the admin who opened it."""
    s, tag, edit = user.settings, _tag(user, mode), _edit(user)
    t = texts.of(lang or user.lang)
    rows: list[list[InlineKeyboardButton]] = []
    if user.group and screen in ("menu", "plan"):
        return _group_screen(user, screen, t)
    if screen == "hi":
        # The language on the first screen too: Telegram's settings guessed
        # it, and whoever it guessed wrong for reads no further.
        return t.greeting(), InlineKeyboardMarkup(inline_keyboard=[
            [_button(t.START, WIZARD, "go", "sec", style=ButtonStyle.PRIMARY)],
            [_lang_button(t, WIZARD)]])
    if screen == "sec":
        text = _heading(mode, screen, t.TITLES["sec"], t) + "\n\n" + t.sections_body()
        rows = _grid([(t.section_button(k, False), _button(
            t.section_button(k, k in s.sections), tag, "sec", k, 1))
            for k in facts.SECTIONS])
    elif screen == "nic":
        text = _heading(mode, screen, t.TITLES["nic"], t) + "\n\n" + t.NICHES_BODY
        rows = _grid([(t.niche_button(n, False), _button(
            t.niche_button(n, n.key in s.niches), tag, "nic", n.key, 1))
            for n in catalog.CATALOG])
    elif screen.startswith("sub."):
        niche = catalog.NICHES[screen[4:]]
        chosen = s.chosen()
        title = t.sub_title(niche, chosen.index(niche) + 1, len(chosen))
        text = _heading(mode, screen, title, t) + "\n\n" + t.SUBS_BODY
        subs = s.subs(niche.key)
        whole = subs == users.ALL
        rows = [[_button(t.checked(t.ALL_SUBS, whole), tag, "sub", niche.key,
                         users.ALL, 1)]]
        rows += _grid([(t.checked(sub.named(t.LANG), True), _button(
            t.checked(sub.named(t.LANG), not whole and sub.key in subs), tag, "sub", niche.key,
            sub.key, int(whole or sub.key not in subs))) for sub in niche.subs])
    elif screen == "bud":
        text = _heading(mode, screen, t.TITLES["bud"], t) + "\n\n" + t.BUDGET_BODY
        rows = _grid([(t.checked(t.budget_button(b), True), _button(
            t.checked(t.budget_button(b), b == s.min_budget_usd), tag, "bud", b))
            for b in users.BUDGETS], width=3)
        # The body's second question, answered by two buttons that each say
        # what they are about — a row each, under the thresholds they are not.
        rows += [[_button(t.checked(label, s.show_no_budget == on), tag, "nob", int(on))]
                 for label, on in ((t.NO_BUDGET_SHOW, True), (t.NO_BUDGET_HIDE, False))]
    elif screen == "sal":
        text = _heading(mode, screen, t.TITLES["sal"], t) + "\n\n" + t.SALARY_BODY
        rows = _grid([(t.checked(t.salary_button(b), True), _button(
            t.checked(t.salary_button(b), b == s.min_salary_usd), tag, "sal", b))
            for b in users.SALARIES], width=3)
        rows += [[_button(t.checked(label, s.show_no_salary == on), tag, "nos", int(on))]
                 for label, on in ((t.NO_SALARY_SHOW, True), (t.NO_SALARY_HIDE, False))]
    elif screen == "fmt":
        # As a niche's sub-niches: every format until one is picked.
        text = _heading(mode, screen, t.TITLES["fmt"], t) + "\n\n" + t.FORMATS_BODY
        whole = not s.exclude_formats
        rows = [[_button(t.checked(t.ALL_FORMATS, whole), tag, "fmt", users.ALL, 1)]]
        rows += _grid([(t.format_button(f, False), _button(
            t.format_button(f, not whole and f not in s.exclude_formats), tag, "fmt", f,
            int(whole or f in s.exclude_formats))) for f in facts.WORK_FORMATS], width=3)
    elif screen == "mkt":
        text = _heading(mode, screen, t.TITLES["mkt"], t) + "\n\n" + t.MARKETS_BODY
        rows = _grid([(t.market_button(m, False), _button(
            t.market_button(m, s.leaves_out(m)), tag, "mkt", m.country,
            int(not s.leaves_out(m)))) for m in users.MARKETS])
    elif screen == "src":
        # As the countries: everything comes until a place is left out.
        text = _heading(mode, screen, t.TITLES["src"], t) + "\n\n" + t.PLACES_BODY
        rows = _grid([(t.place_button(p, False), _button(
            t.place_button(p, p in s.exclude_places), tag, "src", p,
            int(p not in s.exclude_places))) for p in places()])
    elif screen == "sum":
        # The setup's last screen and the filters' hub: «Готово» first, then
        # each filter as a button — answered already by its default, and
        # changed here or later in /settings.
        text = t.summary_screen(user, places_apply())
        rows = [[_button(t.DONE, _tag(user, WIZARD), "go", "done",
                         style=ButtonStyle.SUCCESS)]]
        rows += _grid([(t.PARTS[k], _button(t.PARTS[k], _tag(user, EDIT), "go", k))
                       for k in _filters(user)])
        rows.append([_button(t.BACK, _tag(user, WIZARD), "go",
                             _walk(user, WIZARD, "sum")[-2])])
        return text, InlineKeyboardMarkup(inline_keyboard=rows)
    elif screen == "menu":
        head = f"{t.MENU_HEAD}\n{t.status(user)}\n{t.plan_line(user)}"
        if len(user.every_profile) == 1:
            # One profile is the menu itself, as it was before there were
            # profiles: its parts a tap away.
            first = user.view(user.every_profile[0][0]) or user
            first_tag = _tag(first, EDIT)
            rows = _grid([(t.PARTS[k], _button(t.PARTS[k], first_tag, "go", k))
                          for k in ["sec", "nic", *_filters(first)]])
            text = f"{head}\n\n{_summary(first, t)}\n\n{t.MENU_ASK}"
        else:
            rows = _profile_rows(user, t)
            text = f"{head}\n\n" + "\n".join(t.profiles_lines(user))
        rows.append([_button(t.NEW_PROFILE, EDIT, "go", "new"),
                     _button(t.TARIFF, EDIT, "go", "plan")])
        # The groups only for whoever pays for one: everyone else finds
        # Team in /tariff, and a button to an empty list is clutter.
        if store.groups_of(user.id):
            rows.append([_button(t.GROUPS_BUTTON, EDIT, "go", "groups")])
        # The numbers and support share a row, and the switch has its own, in
        # every state: it is the last thing on the screen whichever way it
        # points, and never half a row away from a button that only looks.
        rows += [[_button(t.STATS, EDIT, "go", "me"), _button(t.SUPPORT, EDIT, "go", "sup")],
                 [_lang_button(t, EDIT)], [_switch(user, t)]]
        return text, InlineKeyboardMarkup(inline_keyboard=rows)
    elif screen == "prof":
        # One profile of several: what it is, and its parts.
        frozen = [t.frozen_line(user), ""] if user.frozen(user.profile) else []
        text = "\n".join([f"<b>{t.profile_name(s)}</b>", "", *frozen, _summary(user, t)])
        rows = _grid([(t.PARTS[k], _button(t.PARTS[k], tag, "go", k))
                      for k in ["sec", "nic", *_filters(user)]])
        if frozen:
            rows.append([_button(t.TARIFF, edit, "go", "plan")])
        rows += [[_button(t.DELETE_PROFILE, tag, "go", "del")],
                 [_button(t.TO_MENU, edit, "go", "menu")]]
        return text, InlineKeyboardMarkup(inline_keyboard=rows)
    elif screen == "del":
        text = t.delete_ask(s)
        rows = [[_button(t.DELETE_YES, tag, "drop", 1)],
                [_button(t.DELETE_NO, tag, "go", "prof")]]
        return text, InlineKeyboardMarkup(inline_keyboard=rows)
    elif screen == "new":
        text = f"<b>{t.NEW_TITLE}</b>\n\n{t.NEW_SECTION_BODY}"
        rows = _grid([(t.section_button(k, False), _button(
            t.section_button(k, False), edit, "go", f"new.{k}")) for k in facts.SECTIONS])
        rows.append([_button(t.TO_MENU, edit, "go", "menu")])
        return text, InlineKeyboardMarkup(inline_keyboard=rows)
    elif screen.startswith("new."):
        section = screen[4:]
        text = (f"<b>{t.NEW_TITLE} · {t.section_button(section, False)}</b>\n\n"
                f"{t.NEW_NICHE_BODY}")
        rows = _grid([(t.niche_button(n, False), _button(
            t.niche_button(n, False), edit, "add", section, n.key)) for n in catalog.CATALOG])
        rows.append([_button(t.BACK, edit, "go", "new")])
        return text, InlineKeyboardMarkup(inline_keyboard=rows)
    elif screen == "plan":
        offers = offered(user)
        text = t.plans_screen(user, bool(offers))
        rows = [[InlineKeyboardButton(text=t.buy_button(plan, months),
                                      callback_data=f"{BUY}{plan}:{months}")]
                for plan, months in offers]
        rows += [[_button(t.TEAM_BUTTON, EDIT, "go", "addgroup")],
                 [_button(t.TO_MENU, EDIT, "go", "menu")]]
        return text, InlineKeyboardMarkup(inline_keyboard=rows)
    elif screen == "groups":
        groups = store.groups_of(user.id)
        rows = [[_button(t.group_button(g), _edit(g), "go", "menu")] for g in groups]
        rows += [[_button(t.TEAM_BUTTON, EDIT, "go", "addgroup")],
                 [_button(t.TO_MENU, EDIT, "go", "menu")]]
        return t.groups_screen(groups), InlineKeyboardMarkup(inline_keyboard=rows)
    elif screen == "addgroup":
        rows = _team_buttons(0, t)
        rows.append([_button(t.TO_PLANS, EDIT, "go", "plan")])
        return (t.team_screen(bool(store.groups_of(user.id))),
                InlineKeyboardMarkup(inline_keyboard=rows))
    elif screen == "me":
        spans, kept = own_numbers(user)
        one = s if len(user.active_profiles) == 1 else None
        text = t.me_html(spans, kept, one, state=t.feed_state(user))
        rows = [[_switch(user, t)]] if user.paused or user.stopped else []
        rows.append([_button(t.SETTINGS, EDIT, "go", "menu")])
        return text, InlineKeyboardMarkup(inline_keyboard=rows)
    elif screen == "sup":
        return support(user, t=t)
    elif screen == "done":
        text = t.done_text(user)
        rows = [[_button(t.SETTINGS, EDIT, "go", "menu")]]
        return text, InlineKeyboardMarkup(inline_keyboard=rows)
    else:
        raise ValueError(f"no screen {screen!r}")
    if nav := _nav(user, mode, screen, t):
        rows.append(nav)
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def _profile_rows(user: users.User, t: ModuleType) -> list[list[InlineKeyboardButton]]:
    """A button a profile, for the menu of a user — or a group — with
    several."""
    edit = _edit(user)
    return [[_button(t.profile_button(i, s, user.frozen(pid)), f"{edit}.{pid}", "go", "prof")]
            for i, (pid, s) in enumerate(user.every_profile, 1)]


def _group_screen(group: users.User, screen: str, t: ModuleType
                  ) -> tuple[str, InlineKeyboardMarkup]:
    """A group's menu — where it stands, its profiles or the parts of its
    one, and the way to add the bot, renew Team, go back to «Мои группы» —
    or its plan, with a button a term to renew it."""
    edit = _edit(group)
    if screen == "plan":
        offered = bool(group_offered(group))
        rows = _team_buttons(group.group, t) if offered else []
        rows.append([_button(t.TO_MENU, edit, "go", "menu")])
        return (t.group_plans_screen(group, offered),
                InlineKeyboardMarkup(inline_keyboard=rows))
    text, rows = t.group_head(group), []
    # The link a payment gave, while unused and Team runs; a group the bot
    # was removed from takes it back by any, and says so (groups.on_member).
    token = (store.group_token(group.group) if not group.set_up
             else "back" if not group.present else None)
    if token and bot_name:
        rows.append([InlineKeyboardButton(
            text=t.GROUP_ADD, url=f"https://t.me/{bot_name}?startgroup={token}")])
    if group.set_up:
        if len(group.every_profile) == 1:
            first = group.view(group.every_profile[0][0]) or group
            rows += _grid([(t.PARTS[k], _button(t.PARTS[k], _tag(first, EDIT), "go", k))
                           for k in ["sec", "nic", *_filters(first)]])
            text += f"\n\n{_summary(first, t)}"
        else:
            rows += _profile_rows(group, t)
            text += "\n\n" + "\n".join(t.profiles_lines(group))
        rows.append([_button(t.NEW_PROFILE, edit, "go", "new")])
    rows += [[_button(t.GROUP_RENEW, edit, "go", "plan")],
             [_button(t.TO_GROUPS, EDIT, "go", "groups")]]
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def _team_buttons(group_id: int, t: ModuleType) -> list[list[InlineKeyboardButton]]:
    """A button a term of a group's plan: for the group `group_id`, or with 0
    a new one."""
    return [[InlineKeyboardButton(text=t.buy_button(plan, months),
                                  callback_data=f"{TEAM_BUY}{group_id}:{plan}:{months}")]
            for plan, months in group_offers()]


def group_offers() -> list[tuple[str, int]]:
    """The group's plans on sale, (plan, months) in PRICES' order."""
    return [(plan, months) for plan, months in users.PRICES if users.allows(plan).group]


def group_offered(group: users.User) -> list[tuple[str, int]]:
    """What a group can be renewed with: nothing while its plan has no end
    — given by /plan — whose term a payment would only cut short."""
    if group.allows.group and group.paid_until is None:
        return []
    return group_offers()


# The button that buys a plan, billing.py's to answer: `pay:buy:<plan>:<months>`.
BUY = "pay:buy:"
# And a group's: `pay:grp:<group id, 0 for a new one>:<plan>:<months>`.
TEAM_BUY = "pay:grp:"


def offered(user: users.User) -> list[tuple[str, int]]:
    """What /tariff offers this user, (plan, months) in PRICES' order: every
    plan with a price but those cheaper than the one running — its days
    would only turn into fewer of the cheaper one's — and nothing to someone
    whose plan has no end (/plan): there is nothing to extend."""
    if users.ends(user.plan) and user.paid_until is None:
        return []
    running = users.PRICES.get((user.plan, 1), 0)
    return [(plan, months) for plan, months in users.PRICES
            if users.PRICES[(plan, 1)] >= running and not users.allows(plan).group]


# --- what a tap does ---------------------------------------------------------

class _Stale(Exception):
    """A button whose data this version cannot read, or that names a section,
    a niche or an amount it does not offer."""


def _on(flag: str) -> bool:
    if flag not in ("0", "1"):
        raise _Stale(flag)
    return flag == "1"


def _rank(screen: str) -> int:
    return _RANK[screen.partition(".")[0]]


def go(user: users.User, mode: str, target: str, t: ModuleType | None = None
       ) -> tuple[str, str, str]:
    """Where a tap that leads somewhere lands: (mode, screen, what to say).

    The mode is the user's, not the button's: everything is a part of the
    settings once set up, and before that everything but a filter is the
    setup. The setup's own screens become the menu once set up, the menu and
    the numbers its summary before; a screen this user no longer has gives
    way to where it was opened from, and a step forward past a question not
    answered yet lands on that question. «Готово» on the summary is where
    setup finishes. What to say is in the words `t` of whoever tapped —
    the user's own by default."""
    s, said, t = user.settings, "", t or texts.of(user.lang)
    if user.set_up and target in _WIZARD_ONLY or user.group and target in _PERSON_ONLY:
        target = "menu"
    if not user.set_up and (target in _SET_UP_ONLY or target.startswith("new.")):
        # Their settings, numbers, profiles and plan, before there is a feed:
        # the setup.
        target = "sum"
    if target in ("prof", "del") and len(user.every_profile) < 2:
        # One profile is the menu itself, and it cannot be deleted.
        target, said = "menu", t.LAST_PROFILE if target == "del" else ""
    if target.startswith("new.") and target[4:] not in facts.SECTIONS:
        raise _Stale(target)
    if user.set_up and target.partition(".")[0] == "new" \
            and len(user.every_profile) >= user.allows.profiles:
        # As many profiles as the plan allows: the plans, and why.
        target, said = "plan", t.more_profiles(user)
    if target.startswith("sub.") and target[4:] not in [n.key for n in s.chosen()]:
        target = "nic"
    if target in _FILTERS and target not in _steps(user):
        # The budget with orders off, the salary with vacancies off, or a
        # filter the plan does not have: a button of a screen drawn before
        # that, and said to be one — the screen it lands on may read exactly
        # as the one tapped.
        target, said = home(user), t.STALE
    if target.partition(".")[0] not in _RANK or (
            "." in target and not target.startswith(("sub.", "new."))):
        raise _Stale(target)
    mode = EDIT if user.set_up or target in _FILTERS else WIZARD
    gap = s.missing()
    if gap is not None:
        question = "sec" if gap == "sections" else "nic"
        if _rank(target) > _rank(question):
            return WIZARD, question, t.NEED_SECTION if question == "sec" else t.NEED_NICHE
    if target == "done":
        # Finishing setup is asking for cards, whatever /stop said before it;
        # the first time, it starts the trial.
        trial = store.finish_setup(user.id, users.TRIAL_PLAN, users.TRIAL_DAYS)
        log.info("user %s finished setup%s", user.id,
                 f", {users.TRIAL_PLAN} for {users.TRIAL_DAYS} days" if trial else "")
    return mode, target, said


def _landed(user: users.User, mode: str, screen: str, t: ModuleType
            ) -> tuple[str, str, str]:
    """Where a tap that changed a filter lands. The change is saved whatever
    the screen — a threshold tapped on a screen drawn before its section was
    turned off is kept for when it is on again — so the button is not said to
    be dead, as one that only leads to that screen is."""
    mode, screen, said = go(user, mode, screen, t)
    return mode, screen, "" if said == t.STALE else said


def apply(user: users.User, data: str, t: ModuleType | None = None
          ) -> tuple[str, str, str, int]:
    """What a tap changes, saved before this returns; then where it lands, as
    `go` says, and the profile whose screen it is (0: the first). No await
    in here: two quick taps are two whole changes, never two halves of
    one. What to say is in the words `t` of whoever tapped: the user's own
    by default, and for a group's button the owner's or admin's."""
    t = t or texts.of(user.lang)
    parts = data.split(":")
    drawn, _, profile = parts[1].partition(".") if len(parts) > 1 else ("", "", "")
    # A group's buttons are its own: never a user's, nor another group's.
    own = (_edit(user),) if user.group else (WIZARD, EDIT)
    if len(parts) < 4 or parts[0] != PREFIX[:-1] or drawn not in own \
            or (profile and not (profile.isascii() and profile.isdigit())):
        raise _Stale(data)
    if profile:
        view = user.view(int(profile))
        if view is None:
            # A button of a profile deleted since.
            return (*go(user, EDIT, "menu", t)[:2], t.PROFILE_GONE, 0)
        user = view
    verb, args = parts[2], parts[3:]
    if verb == "add":
        return _add(user, args, data, t)
    mode, screen, said = _change(user, verb, args, data, t)
    return mode, screen, said, user.profile


def _add(user: users.User, args: list[str], data: str, t: ModuleType
         ) -> tuple[str, str, str, int]:
    """A new profile of a section and a niche, taken whole, as far as the
    plan allows: on to its sub-niches. One the user has already is opened
    instead; past the plan's number, the plans."""
    if len(args) != 2 or args[0] not in facts.SECTIONS or args[1] not in catalog.NICHES:
        raise _Stale(data)
    if not user.set_up:
        return (*go(user, WIZARD, "sum", t)[:2], "", 0)
    section, niche = args
    for pid, s in user.every_profile:
        if s.sections == [section] and list(s.niches) == [niche]:
            # Its screen, as `go` has it: the menu when it is the only one.
            mode, screen, _ = go(user.view(pid) or user, EDIT, "prof", t)
            return mode, screen, t.PROFILE_EXISTS, pid
    new = store.add_profile(user.id, users.Settings(sections=[section], niches={niche: users.ALL}),
                            user.allows.profiles)
    if new is None:
        return EDIT, "plan", t.more_profiles(user), 0
    log.info("user %s added profile %s: %s %s", user.id, new, section, niche)
    return EDIT, f"sub.{niche}", t.PROFILE_ADDED, new


def _save(user: users.User, s: users.Settings) -> None:
    store.save_settings(user.id, s, user.profile)


def _change(user: users.User, verb: str, args: list[str], data: str, t: ModuleType
            ) -> tuple[str, str, str]:
    """`apply` for a verb of one profile's screens, `user` a view of it."""
    # The mode a button was drawn in is not trusted: a setup's button tapped
    # after the setup is a part's, and a filter is a part always (`go`).
    mode = EDIT if user.set_up or verb in _FILTER_VERBS else WIZARD
    s, allow = user.settings, user.allows
    if verb == "go":
        return go(user, mode, args[0], t)
    if verb == "pause":
        if user.group:
            raise _Stale(data)
        if not user.set_up:
            return go(user, WIZARD, "sum", t)
        on = _on(args[0])
        if on and user.stopped:
            # A stop is the stronger of the two: a pause under it would only
            # be what /start comes back to.
            return EDIT, "menu", t.STOPPED_TOAST
        if on:
            store.set_flag(user.id, "paused", True)
        else:
            store.resume(user.id)
        return EDIT, "menu", t.PAUSED_TOAST if on else t.RESUMED_TOAST
    if verb == "lang" and len(args) == 1 and args[0] in users.LANGS:
        # A person's language, and their groups' with it (store.set_lang);
        # the screen they were on comes back in it, and says so in it.
        if user.group:
            raise _Stale(data)
        store.set_lang(user.id, args[0])
        mode, screen, _ = go(user, mode, "hi")
        return mode, screen, texts.of(args[0]).LANG_SET
    if verb == "sec" and len(args) == 2 and args[0] in facts.SECTIONS:
        # A profile has one section: a tap picks it. A profile kept from
        # before profiles may have both, both marked: a tap on one takes it
        # off, as it did then, rather than taking the other.
        key, on, had = args[0], _on(args[1]), _filters(user)
        if key in s.sections:
            if len(s.sections) == 1:
                return mode, "sec", ""
            users.set_section(s, key, False)
        elif on:
            users.set_section(s, key, True)
        else:
            return mode, "sec", ""
        _save(user, s)
        # A section brings its filters to the menu: said, since the menu the
        # user comes back to is not the one they left.
        now = _filters(user)
        came = [x for x in now if x not in had]
        went = [x for x in had if x not in now]
        return mode, "sec", t.section_toast(s.sections[0], came, went) if user.set_up else ""
    if verb == "nic" and len(args) == 2 and args[0] in catalog.NICHES:
        # One niche a profile, as the section — and, as there, a tap on one
        # of the several a profile kept from before has takes it off.
        key, on = args[0], _on(args[1])
        narrowed = {n.key for n in s.chosen() if s.subs(n.key) != users.ALL}
        if key in s.niches:
            if len(s.niches) == 1:
                return mode, "nic", ""
            lost = [catalog.NICHES[key]]
            users.set_niche(s, key, False)
        elif on:
            lost = [n for n in s.chosen() if n.key != key]
            users.set_niche(s, key, True)
        else:
            return mode, "nic", ""
        _save(user, s)
        # The niches a pick took away are said by name; one alone only when
        # it was narrowed, since its sub-niches went with it and a niche put
        # back starts whole.
        if len(lost) > 1:
            return mode, "nic", t.niches_off_toast(lost)
        if lost and lost[0].key in narrowed:
            return mode, "nic", t.niche_off_toast(lost[0])
        return mode, "nic", ""
    if verb == "drop" and args == ["1"] and user.set_up:
        if not store.drop_profile(user.id, user.profile):
            return EDIT, "menu", t.LAST_PROFILE
        log.info("user %s deleted profile %s", user.id, user.profile)
        return EDIT, "menu", t.DELETED
    if verb == "sub" and len(args) == 3 and args[0] in catalog.NICHES:
        niche, sub, on = catalog.NICHES[args[0]], args[1], _on(args[2])
        if sub != users.ALL and sub not in {x.key for x in niche.subs}:
            raise _Stale(data)
        if niche.key not in s.niches:
            return mode, "nic", t.NICHE_GONE
        users.set_sub(s, niche.key, sub, on)
        _save(user, s)
        return mode, f"sub.{niche.key}", ""
    if verb == "bud" and len(args) == 1 and allow.filters:
        amount = int(args[0]) if args[0].isdigit() else -1
        if amount not in users.BUDGETS:
            raise _Stale(data)
        s.min_budget_usd = amount
        _save(user, s)
        return _landed(user, mode, "bud", t)
    if verb == "nob" and len(args) == 1 and allow.filters:
        s.show_no_budget = _on(args[0])
        _save(user, s)
        return _landed(user, mode, "bud", t)
    if verb == "sal" and len(args) == 1 and allow.filters:
        amount = int(args[0]) if args[0].isdigit() else -1
        if amount not in users.SALARIES:
            raise _Stale(data)
        s.min_salary_usd = amount
        _save(user, s)
        return _landed(user, mode, "sal", t)
    if verb == "nos" and len(args) == 1 and allow.filters:
        s.show_no_salary = _on(args[0])
        _save(user, s)
        return _landed(user, mode, "sal", t)
    if verb == "fmt" and len(args) == 2 and allow.filters \
            and args[0] in (*facts.WORK_FORMATS, users.ALL):
        users.set_format(s, args[0], _on(args[1]))
        _save(user, s)
        return _landed(user, mode, "fmt", t)
    if verb == "src" and len(args) == 2 and allow.filters and args[0] in texts.PLACES:
        place, out = args[0], _on(args[1])
        if out and place not in places():
            # A button of a screen drawn when this host read it, or one made
            # up: left out now, it would take effect, unseen, the day it is
            # read again. Putting a place back is harmless either way.
            raise _Stale(place)
        # Every place left out is no feed at all, which the feed's switch
        # says and this screen must not: the last one stays.
        last = out and not set(places()) - set(s.exclude_places) - {place}
        if not last:
            users.set_place(s, place, out)
            _save(user, s)
        mode, screen, _ = _landed(user, mode, "src", t)
        return mode, screen, t.LAST_PLACE if last else t.place_toast(place, out)
    if verb == "mkt" and len(args) == 2 and allow.filters and (m := users.market(args[0])):
        out = _on(args[1])
        users.set_market(s, m, out)
        _save(user, s)
        # The one screen where a tap takes away: said in words each time.
        mode, screen, _ = _landed(user, mode, "mkt", t)
        return mode, screen, t.market_toast(m, out)
    raise _Stale(data)


async def answer_tap(q: CallbackQuery, text: str = "", alert: bool = False) -> None:
    """Answer a tap, so it does not spin. Telegram refuses an answer to a
    query that is too old — a tap made while the bot restarted — and that
    refusal must not cost the redraw of what the tap stored."""
    try:
        await q.answer(text, show_alert=alert)
    except TelegramBadRequest:
        log.info("tap %s answered too late: %s", q.data, text)


async def _show(q: CallbackQuery, text: str, markup: InlineKeyboardMarkup) -> None:
    """The screen, in place of the one tapped. A message Telegram will not let
    the bot edit any more — too old, deleted — gets the screen as a new one,
    rather than a tap that did nothing visible."""
    if isinstance(q.message, Message):
        try:
            await q.message.edit_text(text, reply_markup=markup)
            return
        except TelegramBadRequest as exc:
            if "not modified" in str(exc):
                return
            log.info("screen for %s not editable, sent anew: %s", q.from_user.id, exc)
    await q.bot.send_message(q.from_user.id, text, reply_markup=markup)


async def may_edit(bot: Any, group: users.User, user_id: int) -> bool | None:
    """Whether this user may change a group's feed: its owner always, and
    while the bot is in the group, the group's admins — asked of Telegram at
    every tap, so an admin who stepped down no longer can. None when
    Telegram could not be asked — the network, its own trouble — which is
    no answer that they may not."""
    if user_id == group.owner:
        return True
    if not group.set_up or not group.present:
        return False
    try:
        member = await bot.get_chat_member(group.id, user_id)
    except (TelegramBadRequest, TelegramForbiddenError) as exc:
        log.info("group %s: %s is not its member as Telegram says: %s", group.group, user_id, exc)
        return False
    except TelegramAPIError as exc:
        log.warning("group %s: whether %s is an admin is not known: %s", group.group, user_id, exc)
        return None
    return getattr(member, "status", None) in (ChatMemberStatus.CREATOR,
                                               ChatMemberStatus.ADMINISTRATOR)


# The group a settings button is of: `u:g<id>[.<profile>]:…`.
_GROUP_TAP = re.compile(r"u:g([0-9]{1,12})[.:]")


async def _on_group_tap(q: CallbackQuery, group_id: int) -> None:
    """A tap on a group's screen: applied to the group, if whoever tapped
    may change it — or else answered that it is no longer theirs, with
    their own menu. A group the bot is not in yet has its menu and its plan
    and nothing to change."""
    data, who = q.data or "", q.from_user
    # The screens of a group are read by whoever opened them, in their words.
    t = words(who)
    group = store.group(group_id)
    allowed = await may_edit(q.bot, group, who.id) if group is not None else False
    if allowed is None:
        await answer_tap(q, t.GROUP_CHECK_FAILED, alert=True)
        return
    if not allowed:
        log.info("group button %s from %s, who may not change it", data, who.id)
        await answer_tap(q, t.GROUP_GONE, alert=True)
        if (user := store.user(who.id)) is not None:
            await _show(q, *render(user, *go(user, EDIT, "menu")[:2]))
        return
    if not group.set_up:
        screen = "plan" if data.endswith(":go:plan") else "menu"
        await answer_tap(q, "" if data.endswith((":go:menu", ":go:plan"))
                         else t.GROUP_NOT_ADDED)
        await _show(q, *render(group, EDIT, screen, t.LANG))
        return
    try:
        mode, screen, toast, profile = apply(group, data, t)
    except _Stale:
        log.info("stale group button from %s: %s", who.id, data)
        mode, screen, toast, profile = EDIT, "menu", t.STALE, 0
    await answer_tap(q, toast)
    group = store.group(group_id) or group
    if profile:
        group = group.view(profile) or group
    await _show(q, *render(group, mode, screen, t.LANG))


@router.callback_query(F.data.startswith(PREFIX))
async def on_tap(q: CallbackQuery) -> None:
    who = q.from_user
    user = await _join(who, q.bot)
    if found := _GROUP_TAP.match(q.data or ""):
        await _on_group_tap(q, int(found[1]))
        return
    spoke = user.lang
    try:
        mode, screen, toast, profile = apply(user, q.data or "")
    except _Stale:
        # A button an older version drew, or one naming what is no longer
        # offered: said so, and the screen the user would be on now instead.
        log.info("stale settings button from %s: %s", who.id, q.data)
        user = store.user(who.id) or user
        mode, screen, _ = go(user, EDIT, "menu")
        toast, profile = texts.of(user.lang).STALE, 0
    await answer_tap(q, toast)
    if mode == WIZARD and (step := STEP_OF.get(screen.partition(".")[0])):
        store.setup_step(who.id, step)
    user = store.user(who.id) or user
    if profile:
        user = user.view(profile) or user
    await _show(q, *render(user, mode, screen))
    if user.lang != spoke:
        _menus.add(user.id)
        await _own_menu(q.bot, user, who.language_code)
    if screen == "done":
        try:
            await after_setup(user)
        except Exception:
            log.exception("after setup of %s", user.id)


# --- commands ----------------------------------------------------------------

def _private(m: Message) -> bool:
    return m.chat.type == ChatType.PRIVATE


async def _own_menu(bot: Any, user: users.User, code: str | None) -> None:
    try:
        await own_menu(bot, user, code)
    except Exception:
        # The menu is a convenience: a tap or /start answers all the same.
        log.exception("command menu of %s not changed", user.id)


async def _send_screen(m: Message, user: users.User, mode: str, screen: str,
                       above: str = "", lang: str | None = None) -> None:
    text, markup = render(user, mode, screen, lang)
    await m.answer(f"{above}\n\n{text}" if above else text, reply_markup=markup)


async def _send_setup(m: Message, user: users.User) -> None:
    """The setup, for someone who has not finished it: its summary when the
    questions are answered already — they left before «Готово», and what
    they chose is kept — and the greeting otherwise."""
    if user.settings.missing() is None:
        store.setup_step(user.id, STEP_OF["sum"])
        await _send_screen(m, user, WIZARD, "sum", texts.of(user.lang).RESUME_SETUP)
    else:
        await _send_screen(m, user, WIZARD, "hi")


@router.message(Command("start"))
async def cmd_start(m: Message, command: CommandObject) -> None:
    """A new user gets the greeting and the setup it opens; one who has set up
    gets their settings, and is no longer stopped if they were."""
    if not _private(m):
        await m.answer(words(m.from_user).DM_ONLY)
        return
    if (command.args or "").startswith(TEXT_START):
        # The text link on an older card, not a start: whoever taps it wanted
        # that one message.
        await m.answer(words(m.from_user).OLD_TEXT_LINK)
        return
    who = m.from_user
    user = await _join(who, m.bot)
    t = texts.of(user.lang)
    # Digits short of SQLite's integers: a link anyone can type is no crash.
    if (ref := command.args or "").startswith("g") and ref[1:].isascii() \
            and ref[1:].isdigit() and len(ref) <= 19:
        # The link a group's /settings answer carries: its menu, for whoever
        # may change it.
        group = store.group(int(ref[1:]))
        allowed = await may_edit(m.bot, group, who.id) if group is not None else False
        if allowed:
            await _send_screen(m, group, EDIT, "menu", lang=user.lang)
            return
        await m.answer(t.GROUP_GONE if allowed is False else t.GROUP_CHECK_FAILED)
    came_back = user.stopped
    if came_back:
        store.set_flag(user.id, "stopped", False)
        user = store.user(user.id) or user
    if user.set_up:
        # Paused before /stop, they come back paused, and are told so in as
        # many words: «С возвращением» alone read as the feed being back.
        welcome = t.WELCOME_BACK_PAUSED if user.paused else t.WELCOME_BACK
        await _send_screen(m, user, EDIT, "menu", welcome if came_back else "")
    else:
        await _send_setup(m, user)


@router.message(Command("settings"))
async def cmd_settings(m: Message) -> None:
    if not _private(m):
        await m.answer(words(m.from_user).DM_ONLY)
        return
    who = m.from_user
    user = store.user(who.id)
    if user is None or not user.set_up:
        # Nothing to change yet: the setup is what there is.
        await _send_setup(m, await _join(who, m.bot))
        return
    await _send_screen(m, user, EDIT, "menu")


async def _not_set_up(m: Message) -> None:
    """A command about a feed there is not yet: said, with the way to one.
    It makes nobody a user: the button's tap does."""
    user, t = store.user(m.from_user.id), words(m.from_user)
    await m.answer(t.NOT_SET_UP, reply_markup=setup_button(user, t))


@router.message(Command("me"))
async def cmd_me(m: Message) -> None:
    """The user's own numbers: the cards that came today, in the last week and
    month and in all, by section, niche and place, how many times they pressed
    «Отписал», and what their filters kept from them — a screen like the
    settings', with the menu a tap away."""
    if not _private(m):
        await m.answer(words(m.from_user).DM_ONLY)
        return
    user = store.user(m.from_user.id)
    if user is None or not user.set_up:
        await _not_set_up(m)
        return
    await _send_screen(m, user, EDIT, "me")


@router.message(Command("support"))
async def cmd_support(m: Message) -> None:
    """Whom to write to, with a button for each. Not private-only, like /help:
    a question asked in a group is answered there. It makes nobody a user."""
    user = store.user(m.from_user.id)
    text, markup = support(user, _private(m), words(m.from_user, user))
    await m.answer(text, reply_markup=markup)

@router.message(Command("tariff"))
async def cmd_tariff(m: Message) -> None:
    """The plans: the user's, what each gives and costs, and the buttons
    that pay for one."""
    if not _private(m):
        await m.answer(words(m.from_user).DM_ONLY)
        return
    user = store.user(m.from_user.id)
    if user is None or not user.set_up:
        await _not_set_up(m)
        return
    await _send_screen(m, user, EDIT, "plan")


@router.message(Command("pause"))
async def cmd_pause(m: Message) -> None:
    if not _private(m):
        await m.answer(words(m.from_user).DM_ONLY)
        return
    user = store.user(m.from_user.id)
    if user is None or not user.set_up:
        await _not_set_up(m)
    elif user.stopped:
        # Stopped is the stronger of the two, and every screen says the feed
        # is stopped: a pause set under it would change no word of them.
        await m.answer(texts.of(user.lang).PAUSE_WHEN_STOPPED, reply_markup=shortcuts(user))
    elif user.paused:
        await m.answer(texts.of(user.lang).ALREADY_PAUSED, reply_markup=shortcuts(user))
    else:
        store.set_flag(user.id, "paused", True)
        await m.answer(texts.of(user.lang).PAUSED,
                       reply_markup=shortcuts(store.user(user.id) or user))


@router.message(Command("resume"))
async def cmd_resume(m: Message) -> None:
    """Undoes /pause, and /stop too: whoever types it wants the cards back."""
    if not _private(m):
        await m.answer(words(m.from_user).DM_ONLY)
        return
    user = store.user(m.from_user.id)
    if user is None or not user.set_up:
        await _not_set_up(m)
    elif not (user.paused or user.stopped):
        await m.answer(texts.of(user.lang).ALREADY_ON, reply_markup=shortcuts(user))
    else:
        store.resume(user.id)
        await m.answer(texts.of(user.lang).RESUMED,
                       reply_markup=shortcuts(store.user(user.id) or user))


@router.message(Command("stop"))
async def cmd_stop(m: Message) -> None:
    """Nothing more is sent; the settings stay for /start."""
    if not _private(m):
        await m.answer(words(m.from_user).DM_ONLY)
        return
    user = store.user(m.from_user.id)
    t = words(m.from_user, user)
    if user is None or user.stopped:
        has_feed = user is not None and user.set_up
        await m.answer(t.ALREADY_STOPPED if has_feed else t.ALREADY_STOPPED_NEW,
                       reply_markup=shortcuts(user) if user else None)
        return
    store.set_flag(user.id, "stopped", True)
    user = store.user(user.id) or user
    await m.answer(t.STOPPED if user.set_up else t.STOPPED_NEW,
                   reply_markup=shortcuts(user))


async def unknown(m: Message) -> None:
    """Whatever a user writes in the DM that no command takes: free text, a
    sticker, a mistyped command. Nobody reads it, so instead of silence the
    bot says where things are — someone not set up yet gets the setup, as
    /settings would give them; someone set up, whether their feed is on —
    «почему ничего не приходит?» is what a paused user writes — and the
    buttons that lead on. Registered after every command (telegram.py's last
    router); a banned user never gets this far (the Gate)."""
    who = m.from_user
    user = store.user(who.id)
    if user is None or not user.set_up:
        await _send_setup(m, await _join(who, m.bot))
        return
    command = (m.text or "").startswith("/")
    await m.answer(texts.of(user.lang).unknown(texts.feed_state(user), command),
                   reply_markup=shortcuts(user, stats=True))


# --- the gate ----------------------------------------------------------------

class Gate(BaseMiddleware):
    """Before any handler, for every message and tap: whoever it is from, if
    they are a user, was active just now and is reachable again. A banned one
    gets the short refusal — to a tap, and to anything they write in the DM,
    with whom to write to if it is a mistake — and nothing else happens.
    Nothing is said in a group: the refusal is theirs, not the chat's."""

    async def __call__(self, handler: Callable[[Any, dict], Awaitable[Any]],
                       event: Any, data: dict) -> Any:
        who = getattr(event, "from_user", None)
        if who is None or who.is_bot:
            return await handler(event, data)
        message = event if isinstance(event, Message) else getattr(event, "message", None)
        in_dm = message is None or message.chat.type == ChatType.PRIVATE
        user = store.seen_user(who.id, who.full_name, who.username, in_dm)
        if user is not None:
            await _menu_once(event.bot, user, who.language_code)
        if user is None or not user.banned or who.id in ADMINS:
            if isinstance(event, Message) and event.chat.type == ChatType.PRIVATE:
                name = (event.text or "").partition(" ")[0].partition("@")[0]
                if name.startswith("/") and name[1:].lower() in _COUNTED:
                    store.count_command(name[1:].lower())
            return await handler(event, data)
        t = texts.of(user.lang)
        if isinstance(event, CallbackQuery):
            # A window to close, not a line that is gone in a second: it is
            # the only answer this tap will ever get.
            await answer_tap(event, t.BANNED, alert=True)
        elif isinstance(event, Message) and event.chat.type == ChatType.PRIVATE:
            await event.answer(t.banned_notice(support_team()))
        return None


# --- the old feed's subscribers ----------------------------------------------

def invite_old_subscribers() -> int:
    """The one message every subscriber of the old feed gets: it is off, and
    setting up the new one is a minute. Queued in the outbox like anything
    else sent to many users — at Telegram's pace, after the cards, tried
    again when it fails and counted when it is lost — in the transaction that
    marks each of them invited, so neither a restart nor a second start sends
    it twice; someone who blocked the bot meanwhile is marked unreachable
    when their turn comes. How many were queued; the caller wakes the
    sender."""
    if cfg.dry_run:
        # Not queued, and not marked: with DRY_RUN off, they are still owed it.
        if people := store.to_invite():
            log.info("[dry-run] would invite %d subscriber(s) of the old feed to set up",
                     len(people))
        return 0
    # In Russian: the old feed's subscribers read it in Russian, and it is
    # all the bot spoke to them.
    markup = InlineKeyboardMarkup(inline_keyboard=[[
        _button(texts.START, WIZARD, "go", "sec", style=ButtonStyle.PRIMARY)]])
    queued = store.invite_queue({"text": texts.invitation(),
                                 "markup": markup.model_dump(mode="json", exclude_none=True)})
    if queued:
        log.info("invitation to set up queued for %d subscriber(s) of the old feed", queued)
    return queued
