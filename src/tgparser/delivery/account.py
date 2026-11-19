"""The user's side of the bot: /start and the setup it opens, /settings,
/me, /pause, /resume and /stop, the gate that turns a banned user away, and the one
invitation the old feed's subscribers get.

**Screens.** Setup is a walk of screens, one question each, edited in place:
the greeting, sections, niches, the sub-niches of each chosen niche, the
budget (only with orders on), the salary and the work format (only with
vacancies on), the countries and currencies to leave out, and a summary with
«Готово». /settings opens a menu of the same screens, each part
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
         "sum": 8, "menu": 8, "me": 8, "done": 9}
# The filters' screens, in the walk's order: each is there only for the
# sections it is about, and on a plan that has the filters.
_FILTERS = ("bud", "sal", "fmt", "mkt")
# The step of the setup each of its screens is, for the owner's funnel
# (users.STEPS, by index): the filters are one step, since which of them a
# user is asked depends on their sections.
STEP_OF = {"hi": 0, "sec": 1, "nic": 2, "sub": 3, **dict.fromkeys(_FILTERS, 4), "sum": 5,
           "done": users.DONE_STEP}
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
    without its mark, so that a tap that ticks one never moves it."""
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
    """The setup's questions for this user, as they stand: a screen per chosen
    niche, the budget only with orders on, the salary and the work format
    only with vacancies on."""
    s = user.settings
    steps = ["sec", "nic", *(f"sub.{n.key}" for n in s.chosen())]
    if _budget_applies(user):
        steps.append("bud")
    if _vacancy_applies(user):
        steps += ["sal", "fmt"]
    if user.allows.filters:
        steps.append("mkt")
    return steps


def _walk(user: users.User, mode: str, screen: str) -> list[str]:
    """The screens `screen` is one of, in order: the whole setup, or the one
    part of the settings it belongs to."""
    steps = _steps(user)
    if mode == WIZARD:
        return ["hi", *steps, "sum"]
    parts = (["sec"], ["nic", *(x for x in steps if x.startswith("sub."))],
             *([x] for x in _FILTERS))
    return next((p for p in parts if screen in p), [screen])


def _around(user: users.User, mode: str, screen: str) -> tuple[str | None, str | None]:
    """The screens «Назад» and «Дальше» lead to. A part opened from /settings
    starts and ends at home."""
    walk = _walk(user, mode, screen)
    i = walk.index(screen)
    back = walk[i - 1] if i else (home(user) if mode == EDIT else None)
    ahead = walk[i + 1] if i + 1 < len(walk) else (home(user) if mode == EDIT else None)
    return back, ahead


def _heading(user: users.User, mode: str, screen: str, title: str) -> str:
    if mode != WIZARD:
        return texts.part(title)
    # A section's filters are counted until the sections say it is off, so
    # the first screen does not say «из 4» and the next «из 7».
    undecided = user.allows.filters and not user.settings.sections
    numbered = ["sec", "nic", "sub", *(["bud"] if undecided or _budget_applies(user) else []),
                *(["sal", "fmt"] if undecided or _vacancy_applies(user) else []),
                *(["mkt"] if user.allows.filters else [])]
    key = "sub" if screen.startswith("sub.") else screen
    return texts.step(numbered.index(key) + 1, len(numbered), title)


def _nav(user: users.User, mode: str, screen: str) -> list[InlineKeyboardButton]:
    """«Назад» and «Дальше»; in a part of the settings, the last screen's
    «Дальше» is «Готово», back to where the part was opened from. A part of
    one screen has only that «Готово»: «Назад» would lead to the same place,
    and a screen left only by «Назад» reads as if the taps were undone."""
    back, ahead = _around(user, mode, screen)
    if mode == EDIT and len(_walk(user, mode, screen)) == 1:
        return [_button(texts.PART_DONE, mode, "go", home(user))]
    row = []
    if back:
        row.append(_button(texts.BACK, mode, "go", back))
    if ahead:
        label = texts.PART_DONE if mode == EDIT and ahead == home(user) else texts.NEXT
        row.append(_button(label, mode, "go", ahead))
    return row


def _summary(user: users.User) -> str:
    return texts.user_summary(user)


def own_numbers(user: users.User) -> tuple[list[tuple[int, dict[str, int]]], dict[str, int]]:
    """What /me shows a user, and /user an admin: their own numbers over each
    of texts.ME_SPANS, and what their filters kept from them over the last
    texts.KEPT_DAYS — {reason: posts} of match.FILTERS.

    The second is counted when asked, off the orders still kept, and never
    written down: every post held against every user's filters as it comes
    would be a row per user per post, to answer a question a user asks now
    and then. A post that fits their sections and niches and fails a filter
    of theirs counts once, under the first it fails; one that goes to nobody
    whatever the settings (match.deliverable) under none."""
    today = store.day()
    spans = [(days, store.user_numbers(user.id, store.day(1 - days) if days else "", today))
             for days in texts.ME_SPANS]
    kept: Counter[str] = Counter()
    for row in store.orders_since(time.time() - texts.KEPT_DAYS * 86400):
        payload = json.loads(row["payload"])
        if not match.deliverable(payload):
            continue
        why = match.why_not(user.settings, payload, user.allows)
        if why in match.FILTERS:
            kept[why] += 1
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
        rows += _grid([(sub.label, _button(
            texts.checked(sub.label, not whole and sub.key in subs), mode, "sub", niche.key,
            sub.key, int(whole or sub.key not in subs))) for sub in niche.subs])
    elif screen == "bud":
        text = _heading(user, mode, screen, texts.TITLES["bud"]) + "\n\n" + texts.BUDGET_BODY
        rows = _grid([(texts.budget_button(b), _button(
            texts.checked(texts.budget_button(b), b == s.min_budget_usd), mode, "bud", b))
            for b in users.BUDGETS], width=3)
        # The body's last question, answered by two buttons rather than one
        # switch whose label has to be read twice to tell what it does.
        rows.append([_button(texts.checked(label, s.show_no_budget == on), mode, "nob", int(on))
                     for label, on in ((texts.NO_BUDGET_SHOW, True),
                                       (texts.NO_BUDGET_HIDE, False))])
    elif screen == "sal":
        text = _heading(user, mode, screen, texts.TITLES["sal"]) + "\n\n" + texts.SALARY_BODY
        rows = _grid([(texts.salary_button(b), _button(
            texts.checked(texts.salary_button(b), b == s.min_salary_usd), mode, "sal", b))
            for b in users.SALARIES], width=3)
        rows.append([_button(texts.checked(label, s.show_no_salary == on), mode, "nos", int(on))
                     for label, on in ((texts.NO_BUDGET_SHOW, True),
                                       (texts.NO_BUDGET_HIDE, False))])
    elif screen == "fmt":
        text = _heading(user, mode, screen, texts.TITLES["fmt"]) + "\n\n" + texts.FORMATS_BODY
        rows = _grid([(texts.format_button(f, False), _button(
            texts.format_button(f, f not in s.exclude_formats), mode, "fmt", f,
            int(f in s.exclude_formats))) for f in facts.WORK_FORMATS], width=3)
    elif screen == "mkt":
        body = texts.MARKETS_BODY + ("\n" + texts.MARKETS_NONE if mode == WIZARD else "")
        text = _heading(user, mode, screen, texts.TITLES["mkt"]) + "\n\n" + body
        rows = _grid([(texts.market_button(m, False), _button(
            texts.market_button(m, s.leaves_out(m)), mode, "mkt", m.country,
            int(not s.leaves_out(m)))) for m in users.MARKETS])
    elif screen == "sum":
        text = f"{texts.SUMMARY_HEAD}\n\n{_summary(user)}\n\n{texts.SUMMARY_ASK}"
        rows = [[_button(texts.DONE, WIZARD, "go", "done", style=ButtonStyle.SUCCESS)],
                [_button(texts.BACK, WIZARD, "go", _walk(user, WIZARD, "sum")[-2]),
                 _button(texts.CHANGE, EDIT, "go", "menu")]]
        return text, InlineKeyboardMarkup(inline_keyboard=rows)
    elif screen == "menu":
        steps = _steps(user)
        parts = ["sec", "nic", *(x for x in _FILTERS if x in steps)]
        rows = _grid([(texts.PARTS[k], _button(texts.PARTS[k], EDIT, "go", k)) for k in parts])
        if user.set_up:
            status = (texts.STATUS_STOPPED if user.stopped else
                      texts.STATUS_PAUSED if user.paused else texts.STATUS_ON)
            text = f"{texts.MENU_HEAD}\n{status}\n\n{_summary(user)}\n\n{texts.MENU_ASK}"
            on = user.paused or user.stopped
            switch = texts.RESUME if on else texts.PAUSE
            rows += _grid([(texts.STATS, _button(texts.STATS, EDIT, "go", "me")),
                           (switch, _button(switch, EDIT, "pause", int(not on)))])
        else:
            text = f"{texts.CHANGE_HEAD}\n\n{_summary(user)}"
            rows.append([_button(texts.BACK, WIZARD, "go", "sum")])
        return text, InlineKeyboardMarkup(inline_keyboard=rows)
    elif screen == "me":
        spans, kept = own_numbers(user)
        text = texts.me_html(spans, kept, s, paused=user.paused or user.stopped)
        rows = [[_button(texts.SETTINGS, EDIT, "go", "menu")]]
        return text, InlineKeyboardMarkup(inline_keyboard=rows)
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

    The setup walk's own screens become the menu once set up, a screen this
    user's walk no longer has gives way to the nearest one that is, and a step
    forward past a question not answered yet lands on that question. «Готово»
    on the summary is where setup finishes."""
    s = user.settings
    if user.set_up and target in _WIZARD_ONLY:
        target = "menu"
    if target == "me" and not user.set_up:
        # Their own numbers, before there is a feed to count: the setup.
        target = home(user)
    if target in _WIZARD_ONLY:
        mode = WIZARD
    elif target in ("menu", "me"):
        mode = EDIT
    if target.startswith("sub.") and target[4:] not in [n.key for n in s.chosen()]:
        target = "nic"
    steps = _steps(user)
    if target in _FILTERS and target not in steps:
        # The budget with orders off, the salary with vacancies off, or a
        # filter the plan does not have: the setup goes on to what comes
        # after it, a part of the settings home.
        if mode == EDIT:
            target = home(user)
        else:
            after = _FILTERS[_FILTERS.index(target) + 1:]
            target = next((x for x in after if x in steps), "sum")
    if target not in _RANK and not target.startswith("sub."):
        raise _Stale(target)
    gap = s.missing()
    if gap is not None:
        question = "sec" if gap == "sections" else "nic"
        if _rank(target) > _rank(question):
            return mode, question, texts.NEED_SECTION if question == "sec" else texts.NEED_NICHE
    if target == "done":
        store.set_flag(user.id, "set_up", True)
        # Finishing setup is asking for cards, whatever /stop said before it.
        store.set_flag(user.id, "stopped", False)
        log.info("user %s finished setup", user.id)
    return mode, target, ""


def apply(user: users.User, data: str) -> tuple[str, str, str]:
    """What a tap changes, saved before this returns; then where it lands, as
    `go` says. No await in here: two quick taps are two whole changes, never
    two halves of one."""
    parts = data.split(":")
    if len(parts) < 4 or parts[0] != PREFIX[:-1] or parts[1] not in (WIZARD, EDIT):
        raise _Stale(data)
    mode, verb, args = parts[1], parts[2], parts[3:]
    if user.set_up and mode == WIZARD:
        mode = EDIT
    s, allow = user.settings, user.allows
    if verb == "go":
        return go(user, mode, args[0])
    if verb == "pause":
        if not user.set_up:
            return go(user, WIZARD, "sum")
        on = _on(args[0])
        if on:
            store.set_flag(user.id, "paused", True)
        else:
            store.resume(user.id)
        return EDIT, "menu", texts.PAUSED_TOAST if on else texts.RESUMED_TOAST
    if verb == "sec" and len(args) == 2 and args[0] in allow.sections:
        key, on = args[0], _on(args[1])
        if not on and user.set_up and s.sections == [key]:
            return mode, "sec", texts.NEED_SECTION
        users.set_section(s, key, on)
        store.save_settings(user.id, s)
        return mode, "sec", ""
    if verb == "nic" and len(args) == 2 and args[0] in catalog.NICHES:
        key, on = args[0], _on(args[1])
        chosen = [n.key for n in s.chosen()]
        if not on and user.set_up and chosen == [key]:
            return mode, "nic", texts.NEED_NICHE
        if on and key not in chosen and allow.niches is not None and len(chosen) >= allow.niches:
            return mode, "nic", texts.TOO_MANY_NICHES
        users.set_niche(s, key, on)
        store.save_settings(user.id, s)
        return mode, "nic", ""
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
        return go(user, mode, "bud")
    if verb == "nob" and len(args) == 1 and allow.filters:
        s.show_no_budget = _on(args[0])
        store.save_settings(user.id, s)
        return go(user, mode, "bud")
    if verb == "sal" and len(args) == 1 and allow.filters:
        amount = int(args[0]) if args[0].isdigit() else -1
        if amount not in users.SALARIES:
            raise _Stale(data)
        s.min_salary_usd = amount
        store.save_settings(user.id, s)
        return go(user, mode, "sal")
    if verb == "nos" and len(args) == 1 and allow.filters:
        s.show_no_salary = _on(args[0])
        store.save_settings(user.id, s)
        return go(user, mode, "sal")
    if verb == "fmt" and len(args) == 2 and allow.filters and args[0] in facts.WORK_FORMATS:
        changed = users.set_format(s, args[0], _on(args[1]))
        if changed:
            store.save_settings(user.id, s)
        mode, screen, toast = go(user, mode, "fmt")
        # The last format wanted stays: none of them is the vacancies off.
        return mode, screen, toast or ("" if changed else texts.NEED_FORMAT)
    if verb == "mkt" and len(args) == 2 and allow.filters and (m := users.market(args[0])):
        users.set_market(s, m, _on(args[1]))
        store.save_settings(user.id, s)
        return mode, "mkt", ""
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
        mode, screen, _ = go(user, EDIT if user.set_up else WIZARD, home(user))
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
        # Paused before /stop, they come back paused, and the menu says so.
        welcome = texts.WELCOME_BACK_PAUSED if user.paused else texts.WELCOME_BACK
        await _send_screen(m, user, EDIT, "menu", welcome if came_back else "")
    else:
        await _send_screen(m, user, WIZARD, "hi")


@router.message(Command("settings"))
async def cmd_settings(m: Message) -> None:
    if not _private(m):
        await m.answer(texts.DM_ONLY)
        return
    who = m.from_user
    user = store.user(who.id)
    if user is None or not user.set_up:
        # Nothing to change yet: the setup is what there is.
        user = store.join(who.id, who.full_name, who.username)
        await _send_screen(m, user, WIZARD, "hi")
        return
    await _send_screen(m, user, EDIT, "menu")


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
        await m.answer(texts.NOT_SET_UP)
        return
    await _send_screen(m, user, EDIT, "me")


@router.message(Command("pause"))
async def cmd_pause(m: Message) -> None:
    if not _private(m):
        await m.answer(texts.DM_ONLY)
        return
    user = store.user(m.from_user.id)
    if user is None or not user.set_up:
        await m.answer(texts.NOT_SET_UP)
    elif user.paused:
        await m.answer(texts.ALREADY_PAUSED)
    else:
        store.set_flag(user.id, "paused", True)
        await m.answer(texts.PAUSED)


@router.message(Command("resume"))
async def cmd_resume(m: Message) -> None:
    """Undoes /pause, and /stop too: whoever types it wants the cards back."""
    if not _private(m):
        await m.answer(texts.DM_ONLY)
        return
    user = store.user(m.from_user.id)
    if user is None or not user.set_up:
        await m.answer(texts.NOT_SET_UP)
    elif not (user.paused or user.stopped):
        await m.answer(texts.ALREADY_ON)
    else:
        store.resume(user.id)
        await m.answer(texts.RESUMED)


@router.message(Command("stop"))
async def cmd_stop(m: Message) -> None:
    """Nothing more is sent; the settings stay for /start."""
    if not _private(m):
        await m.answer(texts.DM_ONLY)
        return
    user = store.user(m.from_user.id)
    if user is None or user.stopped:
        await m.answer(texts.ALREADY_STOPPED)
        return
    store.set_flag(user.id, "stopped", True)
    await m.answer(texts.STOPPED)


async def unknown(m: Message) -> None:
    """Whatever a user writes in the DM that no command takes: free text, a
    sticker, a mistyped command. Nobody reads it, so instead of silence the
    bot says where things are — someone not set up yet gets the greeting and
    the setup it opens, as /settings would give them; someone set up, the
    buttons and the commands. Registered after every command (telegram.py's
    last router); a banned user never gets this far (the Gate)."""
    who = m.from_user
    user = store.user(who.id)
    if user is None or not user.set_up:
        user = store.join(who.id, who.full_name, who.username)
        await _send_screen(m, user, WIZARD, "hi")
        return
    await m.answer(texts.UNKNOWN)


# --- the gate ----------------------------------------------------------------

class Gate(BaseMiddleware):
    """Before any handler, for every message and tap: whoever it is from, if
    they are a user, was active just now and is reachable again. A banned one
    gets the short refusal to a command or a tap, and nothing else happens."""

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
            await answer_tap(event, texts.BANNED)
        elif isinstance(event, Message) and (event.text or "").startswith("/"):
            await event.answer(texts.BANNED)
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
