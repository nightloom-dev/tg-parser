"""The user's side of the bot: /start and the setup it opens, /settings,
/me, /pause, /resume and /stop, the gate that turns a banned user away, and the one
invitation the old feed's subscribers get.

**Screens.** Setup is a walk of screens, one question each, edited in place:
the greeting, sections, niches, the sub-niches of each chosen niche, and a
summary with «Готово». The filters — the budget (only with orders on), the
salary and the work format (only with vacancies on), the countries and
currencies to leave out, the places a post may come from to leave out — are
no steps of it: each is answered by its
default, and the summary offers them as buttons, so the walk is three
questions long. /settings opens a menu of the same screens, each part
changed on its own; /me is one more screen, the user's own numbers, a tap
from the menu and back. Every screen is drawn by `render` from what the store
holds, so a screen always shows the current choice.

**Buttons.** Callback data is `u:<mode>:<verb>:<args>` — `w` for the setup
walk, `e` for a part opened from /settings — and carries the change it makes
(a section on, a sub-niche off: what it offers, not a toggle) or the screen it
leads to. Nothing about a walk lives in memory: a tap on a screen drawn a week
and a restart ago does what it says, or, when what it says no longer applies,
brings up the screen that does. Every tap is answered, and every change is
saved the moment it is tapped; a user who has finished setup cannot tap away
their last section or niche, so what they are matched on is always whole.

**Who gets cards.** A user who has finished setup and is not paused, stopped,
banned or unreachable (`users.User.gets_cards`, `store.active_users`). Which
cards is the matching's business, in telegram._destinations.

Every word on these screens is in texts.py.
"""

import json
import logging
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware, F, Router
from aiogram.enums import ButtonStyle, ChatType
from aiogram.exceptions import TelegramBadRequest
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
         "src": 7, "sum": 8, "menu": 8, "me": 8, "done": 9, "sup": 0}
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
# The screens of the setup walk alone, and the one of /settings alone.
_WIZARD_ONLY = ("hi", "sum", "done")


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


# --- drawing a screen --------------------------------------------------------

def _data(mode: str, *parts: object) -> str:
    return ":".join(("u", mode, *map(str, parts)))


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
    """Where a part of the settings returns to: the menu once set up, the
    summary of the setup before."""
    return "menu" if user.set_up else "sum"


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


def _heading(user: users.User, mode: str, screen: str, title: str) -> str:
    key = "sub" if screen.startswith("sub.") else screen
    if mode != WIZARD or key not in _NUMBERED:
        return texts.part(title)
    return texts.step(_NUMBERED.index(key) + 1, len(_NUMBERED), title)


def _nav(user: users.User, mode: str, screen: str) -> list[InlineKeyboardButton]:
    """The setup: «Назад» and «Дальше», the way on drawn as the main button.
    A part of the settings: «Готово» on every screen of it, back to where the
    part was opened from — the menu, or the setup's summary — and beside it
    «Назад» and the way on when the part has more screens (the niches and
    their sub-niches). A part of one screen has that «Готово» alone: «Назад»
    would lead to the same place, and a screen left only by «Назад» reads as
    if the taps were undone."""
    back, ahead = _around(user, mode, screen)
    row = [_button(texts.BACK, mode, "go", back)] if back else []
    if mode == EDIT:
        done = texts.PART_DONE if user.set_up else texts.PART_TO_SUMMARY
        row.append(_button(done, mode, "go", home(user)))
    if ahead:
        label = texts.TO_SUBS if mode == EDIT and screen == "nic" else texts.NEXT
        row.append(_button(label, mode, "go", ahead,
                           style=ButtonStyle.PRIMARY if mode == WIZARD else None))
    return row


def _switch(user: users.User) -> InlineKeyboardButton:
    """The feed's one switch, as the menu draws it: off when it is on, and on
    — the one the eye should find — when it is paused or stopped."""
    if user.paused or user.stopped:
        return _button(texts.RESUME, EDIT, "pause", 0, style=ButtonStyle.SUCCESS)
    return _button(texts.PAUSE, EDIT, "pause", 1)


def shortcuts(user: users.User, stats: bool = False) -> InlineKeyboardMarkup | None:
    """The buttons under an answer to a command or to a line of text, so that
    no answer is a dead end: the feed back on when it is off, and the
    settings — with the user's numbers beside them when asked. Nothing for
    someone who has not set up: what they get is the setup."""
    if not user.set_up:
        return None
    rows = [[_switch(user)]] if user.paused or user.stopped else []
    rows.append([_button(texts.SETTINGS, EDIT, "go", "menu"),
                 *([_button(texts.STATS, EDIT, "go", "me")] if stats else [])])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def setup_button(user: users.User | None) -> InlineKeyboardMarkup:
    """«Настроить ленту» under a line that says the feed is not set up: on to
    the summary when the questions are answered already, to the first of
    them otherwise — and for whoever the bot has not met."""
    target = "sum" if user and user.settings.missing() is None else "sec"
    return InlineKeyboardMarkup(inline_keyboard=[[
        _button(texts.START, WIZARD, "go", target, style=ButtonStyle.PRIMARY)]])


def support(user: users.User | None, private: bool = True) -> tuple[str, InlineKeyboardMarkup]:
    """Whom to write to: the screen of /support and of «🛟 Поддержка», with a
    button that opens each one's chat — a link, so no tap of it reaches the
    bot. Under them, in the DM, the way on: the settings for someone set up,
    the setup for anyone else; nothing in a group."""
    rows = [[InlineKeyboardButton(text=texts.support_button(handle), url=f"https://t.me/{handle}",
                                  style=ButtonStyle.PRIMARY)] for handle in support_team()]
    if private and user is not None and user.set_up:
        rows.append([_button(texts.SETTINGS, EDIT, "go", "menu")])
    elif private:
        rows += setup_button(user).inline_keyboard
    return texts.support_screen(support_team()), InlineKeyboardMarkup(inline_keyboard=rows)


def _summary(user: users.User) -> str:
    return texts.user_summary(user, places_apply())


def places_apply() -> bool:
    """Whether the places are a choice here: more than one is read."""
    return len(places()) > 1


def places_for(user: users.User, came_from: list[str]) -> list[str]:
    """The places the matching is given for a post that came from
    `came_from`, for this user: those, while the user keeps a place this
    host reads, and none once they keep none. The screen never lets the last
    place go, but SOURCES can shrink under a choice made when more were read
    — to one place, with no screen left to see it on, or to only those the
    user left out — and that must not quietly end their feed."""
    if not set(places()) - set(user.settings.exclude_places):
        return []
    return came_from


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
        reason = match.why_not(user.settings, payload, user.allows,
                               places_for(user, places_of(payload)))
        kept[reason or texts.FITS] += 1
    return spans, dict(kept)


def render(user: users.User, mode: str, screen: str) -> tuple[str, InlineKeyboardMarkup]:
    """One screen as it stands for this user: its text and its buttons."""
    s, allow = user.settings, user.allows
    rows: list[list[InlineKeyboardButton]] = []
    if screen == "hi":
        return texts.greeting(), InlineKeyboardMarkup(inline_keyboard=[[
            _button(texts.START, WIZARD, "go", "sec", style=ButtonStyle.PRIMARY)]])
    if screen == "sec":
        text = _heading(user, mode, screen, texts.TITLES["sec"]) + "\n\n" + texts.sections_body()
        rows = _grid([(texts.section_button(k, False), _button(
            texts.section_button(k, k in s.sections), mode, "sec", k,
            int(k not in s.sections))) for k in allow.sections])
    elif screen == "nic":
        text = _heading(user, mode, screen, texts.TITLES["nic"]) + "\n\n" + texts.NICHES_BODY
        rows = _grid([(texts.niche_button(n, False), _button(
            texts.niche_button(n, n.key in s.niches), mode, "nic", n.key,
            int(n.key not in s.niches))) for n in catalog.CATALOG])
    elif screen.startswith("sub."):
        niche = catalog.NICHES[screen[4:]]
        chosen = s.chosen()
        title = texts.sub_title(niche, chosen.index(niche) + 1, len(chosen))
        text = _heading(user, mode, screen, title) + "\n\n" + texts.SUBS_BODY
        subs = s.subs(niche.key)
        whole = subs == users.ALL
        rows = [[_button(texts.checked(texts.ALL_SUBS, whole), mode, "sub", niche.key,
                         users.ALL, 1)]]
        rows += _grid([(texts.checked(sub.label, True), _button(
            texts.checked(sub.label, not whole and sub.key in subs), mode, "sub", niche.key,
            sub.key, int(whole or sub.key not in subs))) for sub in niche.subs])
    elif screen == "bud":
        text = _heading(user, mode, screen, texts.TITLES["bud"]) + "\n\n" + texts.BUDGET_BODY
        rows = _grid([(texts.checked(texts.budget_button(b), True), _button(
            texts.checked(texts.budget_button(b), b == s.min_budget_usd), mode, "bud", b))
            for b in users.BUDGETS], width=3)
        # The body's second question, answered by two buttons that each say
        # what they are about — a row each, under the thresholds they are not.
        rows += [[_button(texts.checked(label, s.show_no_budget == on), mode, "nob", int(on))]
                 for label, on in ((texts.NO_BUDGET_SHOW, True), (texts.NO_BUDGET_HIDE, False))]
    elif screen == "sal":
        text = _heading(user, mode, screen, texts.TITLES["sal"]) + "\n\n" + texts.SALARY_BODY
        rows = _grid([(texts.checked(texts.salary_button(b), True), _button(
            texts.checked(texts.salary_button(b), b == s.min_salary_usd), mode, "sal", b))
            for b in users.SALARIES], width=3)
        rows += [[_button(texts.checked(label, s.show_no_salary == on), mode, "nos", int(on))]
                 for label, on in ((texts.NO_SALARY_SHOW, True), (texts.NO_SALARY_HIDE, False))]
    elif screen == "fmt":
        # As a niche's sub-niches: every format until one is picked.
        text = _heading(user, mode, screen, texts.TITLES["fmt"]) + "\n\n" + texts.FORMATS_BODY
        whole = not s.exclude_formats
        rows = [[_button(texts.checked(texts.ALL_FORMATS, whole), mode, "fmt", users.ALL, 1)]]
        rows += _grid([(texts.format_button(f, False), _button(
            texts.format_button(f, not whole and f not in s.exclude_formats), mode, "fmt", f,
            int(whole or f in s.exclude_formats))) for f in facts.WORK_FORMATS], width=3)
    elif screen == "mkt":
        text = _heading(user, mode, screen, texts.TITLES["mkt"]) + "\n\n" + texts.MARKETS_BODY
        rows = _grid([(texts.market_button(m, False), _button(
            texts.market_button(m, s.leaves_out(m)), mode, "mkt", m.country,
            int(not s.leaves_out(m)))) for m in users.MARKETS])
    elif screen == "src":
        # As the countries: everything comes until a place is left out.
        text = _heading(user, mode, screen, texts.TITLES["src"]) + "\n\n" + texts.PLACES_BODY
        rows = _grid([(texts.place_button(p, False), _button(
            texts.place_button(p, p in s.exclude_places), mode, "src", p,
            int(p not in s.exclude_places))) for p in places()])
    elif screen == "sum":
        # The setup's last screen and the filters' hub: «Готово» first, then
        # each filter as a button — answered already by its default, and
        # changed here or later in /settings.
        text = texts.summary_screen(user, places_apply())
        rows = [[_button(texts.DONE, WIZARD, "go", "done", style=ButtonStyle.SUCCESS)]]
        rows += _grid([(texts.PARTS[k], _button(texts.PARTS[k], EDIT, "go", k))
                       for k in _filters(user)])
        rows.append([_button(texts.BACK, WIZARD, "go", _walk(user, WIZARD, "sum")[-2])])
        return text, InlineKeyboardMarkup(inline_keyboard=rows)
    elif screen == "menu":
        parts = ["sec", "nic", *_filters(user)]
        rows = _grid([(texts.PARTS[k], _button(texts.PARTS[k], EDIT, "go", k)) for k in parts])
        text = f"{texts.MENU_HEAD}\n{texts.status(user)}\n\n{_summary(user)}\n\n{texts.MENU_ASK}"
        # The numbers and support share a row, and the switch has its own, in
        # every state: it is the last thing on the screen whichever way it
        # points, and never half a row away from a button that only looks.
        rows += [[_button(texts.STATS, EDIT, "go", "me"), _button(texts.SUPPORT, EDIT, "go", "sup")],
                 [_switch(user)]]
        return text, InlineKeyboardMarkup(inline_keyboard=rows)
    elif screen == "me":
        spans, kept = own_numbers(user)
        text = texts.me_html(spans, kept, s, state=texts.feed_state(user))
        rows = [[_switch(user)]] if user.paused or user.stopped else []
        rows.append([_button(texts.SETTINGS, EDIT, "go", "menu")])
        return text, InlineKeyboardMarkup(inline_keyboard=rows)
    elif screen == "sup":
        return support(user)
    elif screen == "done":
        text = texts.DONE_TEXT
        rows = [[_button(texts.SETTINGS, EDIT, "go", "menu")]]
        return text, InlineKeyboardMarkup(inline_keyboard=rows)
    else:
        raise ValueError(f"no screen {screen!r}")
    if nav := _nav(user, mode, screen):
        rows.append(nav)
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


# --- what a tap does ---------------------------------------------------------

class _Stale(Exception):
    """A button whose data this version cannot read, or that names a section,
    a niche or an amount it does not offer."""


def _on(flag: str) -> bool:
    if flag not in ("0", "1"):
        raise _Stale(flag)
    return flag == "1"


def _rank(screen: str) -> int:
    return _RANK["sub" if screen.startswith("sub.") else screen]


def go(user: users.User, mode: str, target: str) -> tuple[str, str, str]:
    """Where a tap that leads somewhere lands: (mode, screen, what to say).

    The mode is the user's, not the button's: everything is a part of the
    settings once set up, and before that everything but a filter is the
    setup. The setup's own screens become the menu once set up, the menu and
    the numbers its summary before; a screen this user no longer has gives
    way to where it was opened from, and a step forward past a question not
    answered yet lands on that question. «Готово» on the summary is where
    setup finishes."""
    s, said = user.settings, ""
    if user.set_up and target in _WIZARD_ONLY:
        target = "menu"
    if not user.set_up and target in ("menu", "me"):
        # Their settings and their numbers, before there is a feed: the setup.
        target = "sum"
    if target.startswith("sub.") and target[4:] not in [n.key for n in s.chosen()]:
        target = "nic"
    if target in _FILTERS and target not in _steps(user):
        # The budget with orders off, the salary with vacancies off, or a
        # filter the plan does not have: a button of a screen drawn before
        # that, and said to be one — the screen it lands on may read exactly
        # as the one tapped.
        target, said = home(user), texts.STALE
    if target not in _RANK and not target.startswith("sub."):
        raise _Stale(target)
    mode = EDIT if user.set_up or target in _FILTERS else WIZARD
    gap = s.missing()
    if gap is not None:
        question = "sec" if gap == "sections" else "nic"
        if _rank(target) > _rank(question):
            return WIZARD, question, texts.NEED_SECTION if question == "sec" else texts.NEED_NICHE
    if target == "done":
        store.set_flag(user.id, "set_up", True)
        # Finishing setup is asking for cards, whatever /stop said before it.
        store.set_flag(user.id, "stopped", False)
        log.info("user %s finished setup", user.id)
    return mode, target, said


def _landed(user: users.User, mode: str, screen: str) -> tuple[str, str, str]:
    """Where a tap that changed a filter lands. The change is saved whatever
    the screen — a threshold tapped on a screen drawn before its section was
    turned off is kept for when it is on again — so the button is not said to
    be dead, as one that only leads to that screen is."""
    mode, screen, said = go(user, mode, screen)
    return mode, screen, "" if said == texts.STALE else said


def apply(user: users.User, data: str) -> tuple[str, str, str]:
    """What a tap changes, saved before this returns; then where it lands, as
    `go` says. No await in here: two quick taps are two whole changes, never
    two halves of one."""
    parts = data.split(":")
    if len(parts) < 4 or parts[0] != PREFIX[:-1] or parts[1] not in (WIZARD, EDIT):
        raise _Stale(data)
    verb, args = parts[2], parts[3:]
    # The mode a button was drawn in is not trusted: a setup's button tapped
    # after the setup is a part's, and a filter is a part always (`go`).
    mode = EDIT if user.set_up or verb in _FILTER_VERBS else WIZARD
    s, allow = user.settings, user.allows
    if verb == "go":
        return go(user, mode, args[0])
    if verb == "pause":
        if not user.set_up:
            return go(user, WIZARD, "sum")
        on = _on(args[0])
        if on and user.stopped:
            # A stop is the stronger of the two: a pause under it would only
            # be what /start comes back to.
            return EDIT, "menu", texts.STOPPED_TOAST
        if on:
            store.set_flag(user.id, "paused", True)
        else:
            store.resume(user.id)
        return EDIT, "menu", texts.PAUSED_TOAST if on else texts.RESUMED_TOAST
    if verb == "sec" and len(args) == 2 and args[0] in allow.sections:
        key, on = args[0], _on(args[1])
        if not on and user.set_up and s.sections == [key]:
            return mode, "sec", texts.LAST_SECTION
        had = _filters(user)
        changed = on != (key in s.sections)
        users.set_section(s, key, on)
        store.save_settings(user.id, s)
        # A section brings its filters to the menu and takes them away: said,
        # since the menu the user comes back to is not the one they left.
        moved = [x for x in _FILTERS if (x in had) != (x in _filters(user))]
        told = texts.section_toast(key, on, moved) if user.set_up and changed else ""
        return mode, "sec", told
    if verb == "nic" and len(args) == 2 and args[0] in catalog.NICHES:
        key, on = args[0], _on(args[1])
        chosen = [n.key for n in s.chosen()]
        if not on and user.set_up and chosen == [key]:
            return mode, "nic", texts.LAST_NICHE
        if on and key not in chosen and allow.niches is not None and len(chosen) >= allow.niches:
            return mode, "nic", texts.TOO_MANY_NICHES
        # Its sub-niches go with a niche taken off: said when there were any
        # to lose, since a niche put back starts whole.
        lost = not on and key in chosen and s.subs(key) != users.ALL
        users.set_niche(s, key, on)
        store.save_settings(user.id, s)
        return mode, "nic", texts.niche_off_toast(catalog.NICHES[key]) if lost else ""
    if verb == "sub" and len(args) == 3 and args[0] in catalog.NICHES:
        niche, sub, on = catalog.NICHES[args[0]], args[1], _on(args[2])
        if sub != users.ALL and sub not in {x.key for x in niche.subs}:
            raise _Stale(data)
        if niche.key not in s.niches:
            return mode, "nic", texts.NICHE_GONE
        users.set_sub(s, niche.key, sub, on)
        store.save_settings(user.id, s)
        return mode, f"sub.{niche.key}", ""
    if verb == "bud" and len(args) == 1 and allow.filters:
        amount = int(args[0]) if args[0].isdigit() else -1
        if amount not in users.BUDGETS:
            raise _Stale(data)
        s.min_budget_usd = amount
        store.save_settings(user.id, s)
        return _landed(user, mode, "bud")
    if verb == "nob" and len(args) == 1 and allow.filters:
        s.show_no_budget = _on(args[0])
        store.save_settings(user.id, s)
        return _landed(user, mode, "bud")
    if verb == "sal" and len(args) == 1 and allow.filters:
        amount = int(args[0]) if args[0].isdigit() else -1
        if amount not in users.SALARIES:
            raise _Stale(data)
        s.min_salary_usd = amount
        store.save_settings(user.id, s)
        return _landed(user, mode, "sal")
    if verb == "nos" and len(args) == 1 and allow.filters:
        s.show_no_salary = _on(args[0])
        store.save_settings(user.id, s)
        return _landed(user, mode, "sal")
    if verb == "fmt" and len(args) == 2 and allow.filters \
            and args[0] in (*facts.WORK_FORMATS, users.ALL):
        users.set_format(s, args[0], _on(args[1]))
        store.save_settings(user.id, s)
        return _landed(user, mode, "fmt")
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
            store.save_settings(user.id, s)
        mode, screen, _ = _landed(user, mode, "src")
        return mode, screen, texts.LAST_PLACE if last else texts.place_toast(place, out)
    if verb == "mkt" and len(args) == 2 and allow.filters and (m := users.market(args[0])):
        out = _on(args[1])
        users.set_market(s, m, out)
        store.save_settings(user.id, s)
        # The one screen where a tap takes away: said in words each time.
        mode, screen, _ = _landed(user, mode, "mkt")
        return mode, screen, texts.market_toast(m, out)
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


@router.callback_query(F.data.startswith(PREFIX))
async def on_tap(q: CallbackQuery) -> None:
    who = q.from_user
    user = store.join(who.id, who.full_name, who.username)
    try:
        mode, screen, toast = apply(user, q.data or "")
    except _Stale:
        # A button an older version drew, or one naming what is no longer
        # offered: said so, and the screen the user would be on now instead.
        log.info("stale settings button from %s: %s", who.id, q.data)
        user = store.user(who.id) or user
        mode, screen, _ = go(user, EDIT, home(user))
        toast = texts.STALE
    await answer_tap(q, toast)
    if mode == WIZARD and (step := STEP_OF.get(screen.partition(".")[0])):
        store.setup_step(who.id, step)
    user = store.user(who.id) or user
    await _show(q, *render(user, mode, screen))
    if screen == "done":
        try:
            await after_setup(user)
        except Exception:
            log.exception("after setup of %s", user.id)


# --- commands ----------------------------------------------------------------

def _private(m: Message) -> bool:
    return m.chat.type == ChatType.PRIVATE


async def _send_screen(m: Message, user: users.User, mode: str, screen: str,
                       above: str = "") -> None:
    text, markup = render(user, mode, screen)
    await m.answer(f"{above}\n\n{text}" if above else text, reply_markup=markup)


async def _send_setup(m: Message, user: users.User) -> None:
    """The setup, for someone who has not finished it: its summary when the
    questions are answered already — they left before «Готово», and what
    they chose is kept — and the greeting otherwise."""
    if user.settings.missing() is None:
        store.setup_step(user.id, STEP_OF["sum"])
        await _send_screen(m, user, WIZARD, "sum", texts.RESUME_SETUP)
    else:
        await _send_screen(m, user, WIZARD, "hi")


@router.message(Command("start"))
async def cmd_start(m: Message, command: CommandObject) -> None:
    """A new user gets the greeting and the setup it opens; one who has set up
    gets their settings, and is no longer stopped if they were."""
    if not _private(m):
        await m.answer(texts.DM_ONLY)
        return
    if (command.args or "").startswith(TEXT_START):
        # The text link on an older card, not a start: whoever taps it wanted
        # that one message.
        await m.answer(texts.OLD_TEXT_LINK)
        return
    who = m.from_user
    user = store.join(who.id, who.full_name, who.username)
    came_back = user.stopped
    if came_back:
        store.set_flag(user.id, "stopped", False)
        user = store.user(user.id) or user
    if user.set_up:
        # Paused before /stop, they come back paused, and are told so in as
        # many words: «С возвращением» alone read as the feed being back.
        welcome = texts.WELCOME_BACK_PAUSED if user.paused else texts.WELCOME_BACK
        await _send_screen(m, user, EDIT, "menu", welcome if came_back else "")
    else:
        await _send_setup(m, user)


@router.message(Command("settings"))
async def cmd_settings(m: Message) -> None:
    if not _private(m):
        await m.answer(texts.DM_ONLY)
        return
    who = m.from_user
    user = store.user(who.id)
    if user is None or not user.set_up:
        # Nothing to change yet: the setup is what there is.
        await _send_setup(m, store.join(who.id, who.full_name, who.username))
        return
    await _send_screen(m, user, EDIT, "menu")


async def _not_set_up(m: Message) -> None:
    """A command about a feed there is not yet: said, with the way to one.
    It makes nobody a user: the button's tap does."""
    await m.answer(texts.NOT_SET_UP, reply_markup=setup_button(store.user(m.from_user.id)))


@router.message(Command("me"))
async def cmd_me(m: Message) -> None:
    """The user's own numbers: the cards that came today, in the last week and
    month and in all, by section, niche and place, how many times they pressed
    «Отписал», and what their filters kept from them — a screen like the
    settings', with the menu a tap away."""
    if not _private(m):
        await m.answer(texts.DM_ONLY)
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
    text, markup = support(store.user(m.from_user.id), _private(m))
    await m.answer(text, reply_markup=markup)


@router.message(Command("pause"))
async def cmd_pause(m: Message) -> None:
    if not _private(m):
        await m.answer(texts.DM_ONLY)
        return
    user = store.user(m.from_user.id)
    if user is None or not user.set_up:
        await _not_set_up(m)
    elif user.stopped:
        # Stopped is the stronger of the two, and every screen says the feed
        # is stopped: a pause set under it would change no word of them.
        await m.answer(texts.PAUSE_WHEN_STOPPED, reply_markup=shortcuts(user))
    elif user.paused:
        await m.answer(texts.ALREADY_PAUSED, reply_markup=shortcuts(user))
    else:
        store.set_flag(user.id, "paused", True)
        await m.answer(texts.PAUSED, reply_markup=shortcuts(store.user(user.id) or user))


@router.message(Command("resume"))
async def cmd_resume(m: Message) -> None:
    """Undoes /pause, and /stop too: whoever types it wants the cards back."""
    if not _private(m):
        await m.answer(texts.DM_ONLY)
        return
    user = store.user(m.from_user.id)
    if user is None or not user.set_up:
        await _not_set_up(m)
    elif not (user.paused or user.stopped):
        await m.answer(texts.ALREADY_ON, reply_markup=shortcuts(user))
    else:
        store.resume(user.id)
        await m.answer(texts.RESUMED, reply_markup=shortcuts(store.user(user.id) or user))


@router.message(Command("stop"))
async def cmd_stop(m: Message) -> None:
    """Nothing more is sent; the settings stay for /start."""
    if not _private(m):
        await m.answer(texts.DM_ONLY)
        return
    user = store.user(m.from_user.id)
    if user is None or user.stopped:
        has_feed = user is not None and user.set_up
        await m.answer(texts.ALREADY_STOPPED if has_feed else texts.ALREADY_STOPPED_NEW,
                       reply_markup=shortcuts(user) if user else None)
        return
    store.set_flag(user.id, "stopped", True)
    user = store.user(user.id) or user
    await m.answer(texts.STOPPED if user.set_up else texts.STOPPED_NEW,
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
        await _send_setup(m, store.join(who.id, who.full_name, who.username))
        return
    command = (m.text or "").startswith("/")
    await m.answer(texts.unknown(texts.feed_state(user), command),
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
        user = store.seen_user(who.id, who.full_name, who.username)
        if user is None or not user.banned or who.id in ADMINS:
            if isinstance(event, Message) and event.chat.type == ChatType.PRIVATE:
                name = (event.text or "").partition(" ")[0].partition("@")[0]
                if name.startswith("/") and name[1:].lower() in _COUNTED:
                    store.count_command(name[1:].lower())
            return await handler(event, data)
        if isinstance(event, CallbackQuery):
            # A window to close, not a line that is gone in a second: it is
            # the only answer this tap will ever get.
            await answer_tap(event, texts.BANNED, alert=True)
        elif isinstance(event, Message) and event.chat.type == ChatType.PRIVATE:
            await event.answer(texts.banned_notice(support_team()))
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
    markup = InlineKeyboardMarkup(inline_keyboard=[[
        _button(texts.START, WIZARD, "go", "sec", style=ButtonStyle.PRIMARY)]])
    queued = store.invite_queue({"text": texts.invitation(),
                                 "markup": markup.model_dump(mode="json", exclude_none=True)})
    if queued:
        log.info("invitation to set up queued for %d subscriber(s) of the old feed", queued)
    return queued
