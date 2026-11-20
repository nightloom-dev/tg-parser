"""Everything texts.py says to a user, in English: the same names, each
saying what its Russian twin says, for the readers the bot speaks English to
(users.User.lang). `texts.of(lang)` hands out one module or the other, and a
caller reads its words off what it was handed. The owner's view — /users,
/user, /ban, /plan, /broadcast, the payments' alerts (texts.OWNER_ONLY) — is
not here: the owner reads it in Russian whatever their own language.

Short, on «you», one question per screen, and one word for one thing, as in
Russian: a «card» is the bot's message about a gig or a job and a «post» the
original it leads to; the «feed» is the cards coming — on, «paused» or
«stopped»; a press of «Applied» is an «application». A gig is «заказ», a job
«вакансия». Quotes are “ ”, never straight ones. Niches and countries are
named from their catalogs in English (`en`), never here. tests/test_ux.py
holds every name here against texts.py and walks the screens in English.
"""

import html
from datetime import datetime

from ..core import config, facts, users
from ..core import niches as catalog

# What does not change with the language: the states, the numbers the
# screens are built on, the marks — taken from texts.py, so the two never
# disagree.
from .texts import (  # noqa: F401
    CHOSEN,
    COMMAND_CHARS,
    KEPT_DAYS,
    LEFT_OUT,
    LINKEDIN,
    ME_ALL,
    ME_DAYS,
    ME_SHARE_FROM,
    ME_SPANS,
    ME_TODAY,
    ON,
    PAUSED_STATE,
    PAY_ICONS,
    PLAN_NAMES,
    REPOSTS_SHOWN,
    SAMPLE_HOURS,
    SAMPLE_SIZE,
    STOPPED_STATE,
    _applies,
    _group_terms,
    _ul,
    checked,
    feed_state,
    plan_name,
)

LANG = "en"

# --- the sections, as every screen names them --------------------------------

SECTIONS = {
    "order": ("📝", "Gigs", "one-off work: a project, a task, hourly pay"),
    "vacancy": ("💼", "Jobs", "a staff position"),
}


def _niche_list() -> str:
    """«💻 development, 🎨 design, 🎬 video», from the catalog."""
    return ", ".join(f"{n.icon} {n.en.lower()}" for n in catalog.CATALOG)


# --- buttons -----------------------------------------------------------------

START = "🚀 Set up my feed"
POST_BUTTON = "🔗 Open post"
BACK = "← Back"
NEXT = "Next →"
DONE = "✅ Done"
PART_DONE = "Done"
PART_TO_SUMMARY = "← To review"
TO_SUBS = "Areas →"
SETTINGS = "⚙️ Settings"
STATS = "📊 Stats"
PAUSE = "⏸ Pause the feed"
RESUME = "▶️ Turn the feed on"
ALL_SUBS = "All areas"
ALL_FORMATS = "Any format"
NO_BUDGET_SHOW = "No budget — send"
NO_BUDGET_HIDE = "No budget — don't send"
NO_SALARY_SHOW = "No salary — send"
NO_SALARY_HIDE = "No salary — don't send"
PARTS = {"sec": "🗂 Sections", "nic": "🧩 Niches", "bud": "💰 Budget", "sal": "💵 Salary",
         "fmt": "🏠 Work format", "mkt": "🌍 Countries", "src": "📡 Sources"}
# The language a reader can switch to, named in itself: whoever cannot read
# this screen still reads that.
LANG_BUTTON = "🇷🇺 Русский"
LANG_SET = "Language: English"


def section_button(key: str, chosen: bool) -> str:
    icon, name, _ = SECTIONS[key]
    return f"{CHOSEN if chosen else icon} {name}"


def niche_button(niche: catalog.Niche, chosen: bool) -> str:
    return f"{CHOSEN if chosen else niche.icon} {niche.en}"


def money(amount: int) -> str:
    """«$1,000»: the sign first, the thousands apart, as English writes them."""
    return f"${amount:,}"


def budget_button(amount: int) -> str:
    return money(amount) if amount else "Any"


def salary_button(amount: int) -> str:
    return money(amount) if amount else "Any"


def format_name(key: str) -> tuple[str, str]:
    icon, _, name = WORK_FORMATS[key].partition(" ")
    return icon, name


def format_button(key: str, wanted: bool) -> str:
    icon, name = format_name(key)
    return f"{CHOSEN if wanted else icon} {name.capitalize()}"


def market_button(m: users.Market, left_out: bool) -> str:
    return f"{LEFT_OUT if left_out else m.flag} {market_name(m)}"


def place_button(place: str, left_out: bool) -> str:
    icon, name = PLACES[place]
    return f"{LEFT_OUT if left_out else icon} {name}"


def market_name(m: users.Market) -> str:
    """«Russia (₽)»."""
    return f"{m.en} ({m.sign})"


# --- the screens -------------------------------------------------------------

READS = "Telegram chats, Reddit, Hacker News, LinkedIn and industry forums"


def greeting() -> str:
    return (
        "👋 <b>Hi! I find fresh gigs and jobs for freelancers and send them to you "
        "as soon as I find them.</b>\n\n"
        f"I read {READS} and filter out ads, CVs and spam.\n\n"
        f"Niches: {_niche_list()}.\n"
        f"The first {users.TRIAL_DAYS} days on {plan_name(users.TRIAL_PLAN)} are free. "
        "Setup takes a minute — and I'll send you what turned up over the last day right away."
    )


def step(n: int, total: int, title: str) -> str:
    return f"<b>Step {n} of {total} · {title}</b>"


def part(title: str) -> str:
    return f"<b>{title}</b>"


TITLES = {
    "sec": "What should I send?",
    "nic": "Which niche?",
    "bud": "Minimum budget?",
    "sal": "Minimum monthly salary?",
    "fmt": "Which work format?",
    "mkt": "Which countries to exclude?",
    "src": "Which sources to exclude?",
}


def sections_body() -> str:
    lines = [f"{icon} <b>{name}</b> — {about}." for icon, name, about in SECTIONS.values()]
    return "\n".join(lines) + ("\n\nOne section per profile. Need both? That's a second "
                               f"profile, on the {plan_name('pro')} plan.")


NICHES_BODY = "One niche per profile. We'll narrow it down to areas next."


def sub_title(niche: catalog.Niche, n: int, of: int) -> str:
    return f"{niche.icon} {niche.en}" + (f" ({n} of {of})" if of > 1 else "")


SUBS_BODY = ("Which areas? Tick the ones you need — or leave “All areas” to get "
             "everything in this niche.")

BUDGET_BODY = ("Pick a minimum — I won't send gigs that pay less. I convert everything to "
               "dollars and count an hourly rate as a month of work (160 h): $20/hour = "
               "$3,200.\n\nAnd if no budget is given — send it?")

SALARY_BODY = ("Pick a minimum — I won't send jobs that pay less. I convert everything to "
               "dollars a month: other currencies, and hourly or yearly pay too.\n\n"
               "And if no salary is given — send it? Almost every job from LinkedIn is "
               "like that.")

FORMATS_BODY = (f"Tick the ones you need — or leave “{ALL_FORMATS}”. Jobs that don't say "
                "their format come either way.")

MARKETS_BODY = ("Tick a country and I won't send gigs and jobs from there, or paid in its "
                "currency.")

PLACES_BODY = ("Tick a source and I won't send gigs and jobs from it. At least one has to "
               "stay.")

SUMMARY_HEAD = "<b>Almost done! Check:</b>"
SUMMARY_FILTERS = ("<b>Filters</b> — set them now with the buttons below "
                   "or later in /settings:")
SUMMARY_ASK = "Tap “Done” — and I'll send what turned up over the last day right away."
RESUME_SETUP = "👋 Let's go on: your choices are saved — check them and tap “Done”."

DONE_TEXT = (
    "🎉 <b>Done, your feed is on!</b>\n\n"
    "I'll send what turned up over the last day now, and anything new as soon as I "
    "find it.\n\n"
    "/settings — change your settings\n"
    "/me — your stats\n"
    "/tariff — your plan\n"
    "/pause — pause the feed\n"
    "/help — what I can do"
)


def done_text(user: users.User) -> str:
    return f"{DONE_TEXT}\n\n{plan_line(user)}"


MENU_HEAD = "<b>⚙️ Settings</b>"
MENU_ASK = "What would you like to change?"

STATUS_ON = "🟢 Feed is on"
STATUS_PAUSED = "⏸ <b>Feed is paused</b> — no cards are coming"
STATUS_STOPPED = "⏹ <b>Feed is stopped</b> — nothing is coming"


def status(user: users.User) -> str:
    return {ON: STATUS_ON, PAUSED_STATE: STATUS_PAUSED,
            STOPPED_STATE: STATUS_STOPPED}[feed_state(user)]


# --- the summary: what a user has chosen, a line a part ----------------------

def _sections_line(s: users.Settings) -> str:
    if s.sections == ["order", "vacancy"]:
        return "📝 Gigs and 💼 jobs"
    if s.sections == ["order"]:
        return "📝 Gigs only"
    if s.sections == ["vacancy"]:
        return "💼 Jobs only"
    return "🗂 No section chosen"


def _niche_lines(s: users.Settings) -> list[str]:
    lines = []
    for niche in s.chosen():
        subs = s.subs(niche.key)
        named = ("all areas" if subs == users.ALL
                 else ", ".join(catalog.label(niche.key, sub, LANG) for sub in subs or ()))
        lines.append(f"{niche.icon} {niche.en}: {named}")
    return lines or ["🧩 No niche chosen"]


def _budget_line(s: users.Settings) -> str:
    if not s.min_budget_usd:
        return ("💰 Any budget, including none given" if s.show_no_budget
                else "💰 Any budget, but only if given")
    amount = money(s.min_budget_usd)
    return (f"💰 Budget from {amount} or not given" if s.show_no_budget
            else f"💰 Budget from {amount}, only if given")


def _salary_line(s: users.Settings) -> str:
    if not s.min_salary_usd:
        return ("💵 Any salary, including none given" if s.show_no_salary
                else "💵 Any salary, but only if given")
    amount = money(s.min_salary_usd)
    return (f"💵 Salary from {amount} a month or not given" if s.show_no_salary
            else f"💵 Salary from {amount} a month, only if given")


def _formats_line(s: users.Settings) -> str:
    wanted = [format_name(f)[1] for f in facts.WORK_FORMATS if f not in s.exclude_formats]
    if len(wanted) == len(facts.WORK_FORMATS):
        return "🏠 Work format: any"
    return f"🏠 Work format: {', '.join(wanted)}"


def _markets_line(s: users.Settings) -> str:
    out = [market_name(m) for m in users.MARKETS if s.leaves_out(m)]
    return f"🌍 Excluded countries: {', '.join(out) if out else 'none'}"


def _places_line(s: users.Settings) -> str:
    out = [name for key, (_, name) in PLACES.items() if key in s.exclude_places]
    return f"📡 Excluded sources: {', '.join(out) if out else 'none'}"


def _chosen_lines(s: users.Settings) -> list[str]:
    return [_sections_line(s), *_niche_lines(s)]


def _filter_lines_of(s: users.Settings, budget: bool, vacancy: bool,
                     markets: bool, places: bool = True) -> list[str]:
    lines = [_budget_line(s)] if budget else []
    if vacancy:
        lines += [_salary_line(s), _formats_line(s)]
    if markets:
        lines.append(_markets_line(s))
        if places:
            lines.append(_places_line(s))
    return lines


def summary(s: users.Settings, budget: bool, vacancy: bool, markets: bool,
            places: bool = True) -> str:
    return "\n".join([*_chosen_lines(s),
                      *_filter_lines_of(s, budget, vacancy, markets, places)])


def user_summary(user: users.User, places: bool = True) -> str:
    return summary(user.settings, *_applies(user), places)


def summary_screen(user: users.User, places: bool = True) -> str:
    s = user.settings
    lines = [SUMMARY_HEAD, "", *_chosen_lines(s)]
    if held := _filter_lines_of(s, *_applies(user), places):
        lines += ["", SUMMARY_FILTERS, *held]
    return "\n".join([*lines, "", SUMMARY_ASK])


# --- answers to a tap, shown for a moment on top of the chat ------------------

NEED_SECTION = "Pick a section"
NEED_NICHE = "Pick a niche"
NICHE_GONE = "That niche is no longer chosen"
LAST_PLACE = "At least one source has to stay — put another one back first"
PAUSED_TOAST = "Feed paused"
RESUMED_TOAST = "Feed is on again"
STOPPED_TOAST = "Feed is stopped — turn it on first"
STALE = "This button no longer works"


def section_toast(key: str, came: list[str], went: list[str]) -> str:
    if not came and not went:
        return ""
    said = [f"Section: {SECTIONS[key][1]}."]
    if came:
        said.append(f"Settings now have: {', '.join(PARTS[x] for x in came)}.")
    if went:
        said.append(f"No longer there: {', '.join(PARTS[x] for x in went)}.")
    return " ".join(said)


def niches_off_toast(niches: list[catalog.Niche]) -> str:
    names = ", ".join(f"{n.icon} {n.en}" for n in niches)
    return f"One niche per profile — turned off: {names}"


def niche_off_toast(niche: catalog.Niche) -> str:
    return f"{niche.icon} {niche.en}: niche off, areas reset"


def market_toast(m: users.Market, left_out: bool) -> str:
    if left_out:
        return f"{LEFT_OUT} {m.en} and {m.sign} — no longer sending"
    return f"{m.flag} {m.en} and {m.sign} — sending again"


def place_toast(place: str, left_out: bool) -> str:
    icon, name = PLACES[place]
    if left_out:
        return f"{LEFT_OUT} {name} — no longer sending"
    return f"{icon} {name} — sending again"


# --- profiles ----------------------------------------------------------------

NEW_PROFILE = "➕ New profile"
DELETE_PROFILE = "🗑 Delete profile"
DELETE_YES = "🗑 Yes, delete"
DELETE_NO = "No, keep it"
TO_MENU = "← To settings"
NEW_TITLE = "New profile"
NEW_SECTION_BODY = ("A profile is a section, a niche and filters. Cards come for all your "
                    "profiles at once. What should the new one send?")
NEW_NICHE_BODY = "Which niche?"
PROFILE_EXISTS = "You have that profile already — opening it"
PROFILE_ADDED = "Profile added — narrow it down to areas"
PROFILE_GONE = "That profile is gone"
LAST_PROFILE = "This is your only profile — it can only be changed"
DELETED = "Profile deleted"


def profile_name(s: users.Settings) -> str:
    """«📝 Gigs · 💻 Development»."""
    sections = ", ".join(f"{SECTIONS[k][0]} {SECTIONS[k][1]}" for k in s.sections) or "—"
    niches = ", ".join(f"{n.icon} {n.en}" for n in s.chosen()) or "—"
    return f"{sections} · {niches}"


def profile_button(n: int, s: users.Settings, frozen: bool) -> str:
    label = f"{'⏸' if frozen else n}. {profile_name(s)}"
    if len(label) <= 34:
        return label
    icons = " ".join(SECTIONS[k][0] for k in s.sections) + " · " + \
        " ".join(n.icon for n in s.chosen())
    return f"{'⏸' if frozen else n}. {icons}"


def frozen_line(user: users.User) -> str:
    n = user.allows.profiles
    return (f"⏸ <b>Profile inactive</b>: the {plan_name(user.plan)} plan has "
            f"{n} {plural(n, 'profile', 'profiles')}. More — in “{TARIFF}”.")


def profiles_lines(user: users.User) -> list[str]:
    return [f"{'⏸' if user.frozen(pid) else i}. {profile_name(s)}"
            for i, (pid, s) in enumerate(user.every_profile, 1)]


def more_profiles(user: users.User) -> str:
    n = user.allows.profiles
    most = max(a.profiles for a in users.PLANS.values())
    if n >= most:
        return f"There can't be more than {n} {plural(n, 'profile', 'profiles')}"
    return (f"The {plan_name(user.plan)} plan has {n} {plural(n, 'profile', 'profiles')}"
            f". Up to {most} — on Pro.")


def delete_ask(s: users.Settings) -> str:
    return (f"<b>Delete the profile?</b>\n\n{profile_name(s)}\n\n"
            "Its settings will be gone, and its cards will stop coming.")


# --- plans and payments ------------------------------------------------------

TARIFF = "💳 Plan"
TO_PLANS = "← To plans"

_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _day(at: float) -> str:
    """«25 Nov 2026», in RECAP_TZ: spelled out, since «25.11» and «11/25»
    read differently on either side of the ocean."""
    when = datetime.fromtimestamp(at, config.tz())
    return f"{when.day} {_MONTHS[when.month - 1]} {when.year}"


def plan_gives(plan: str) -> str:
    a = users.allows(plan)
    profiles = f"{a.profiles} {plural(a.profiles, 'profile', 'profiles')}"
    if a.profiles > 1:
        profiles = f"up to {profiles}"
    cards = "every card" if a.daily is None else \
        f"up to {a.daily} {plural(a.daily, 'card', 'cards')} a day"
    delay = "instantly" if not a.delay else f"{a.delay // 3600} h late"
    where = f" — into a Telegram group, with a “{TAKE_BUTTON}” button" if a.group else ""
    return f"{profiles}, {cards}, {delay}{where}"


def plan_line(user: users.User) -> str:
    name = f"<b>{plan_name(user.plan)}</b>"
    if not users.ends(user.plan):
        return f"💳 Plan {name}: {plan_gives(user.plan)}"
    if user.paid_until is None:
        return f"💳 Plan {name}, no end date"
    return f"💳 Plan {name} until {_day(user.paid_until)}"


def plans_screen(user: users.User, offers: bool) -> str:
    lines = [f"<b>{TARIFF}</b>", plan_line(user), ""]
    for key in users.plans():
        price = users.PRICES.get((key, 1))
        group = " per group" if users.allows(key).group else ""
        cost = f" · ${price} a month{group}" if price else ""
        lines.append(f"<b>{plan_name(key)}</b> — {plan_gives(key)}{cost}")
    lines += ["", "A profile is a section (gigs or jobs), a niche and filters."]
    if offers:
        lines.append("Payment is in crypto. The term adds to your current one, and moving "
                     "from Plus to Pro converts the days left by price.")
    lines.append(f"A feed into a group — “{TEAM_BUTTON}”: your own plan doesn't change.")
    return "\n".join(lines)


def buy_button(plan: str, months: int) -> str:
    term = {1: "1 month", 3: "3 months", 12: "12 months"}.get(months, f"{months} mo.")
    return f"{plan_name(plan)} · {term} — ${users.PRICES[(plan, months)]}"


def invoice_text(plan: str, months: int, usd: int, test: bool = False) -> str:
    head = f"🧾 <b>Invoice: {plan_name(plan)} for {buy_button(plan, months).split(' · ')[1]}</b>"
    if test:
        return (f"{head}\n\n🧪 Payment isn't connected yet — this is a test invoice. The "
                "button below settles it as if the money had come.")
    return (f"{head}\n\nPay in crypto with the button below; the invoice is good for an hour. "
            "As soon as the payment is confirmed, the plan turns on by itself and I'll let "
            "you know.")


def pay_button(usd: int) -> str:
    return f"💳 Pay ${usd}"


TEST_PAY = "✅ Paid (test)"
INVOICE_FAILED = "Couldn't make the invoice — try again in a couple of minutes."
INVOICE_GONE = "That invoice is gone."
NO_OFFER = "This plan can't be bought right now."


def pay_soon(team: list[str]) -> str:
    return "Payment is coming soon" + (f" — for now, write to {contacts(team)}" if team else "") \
        + "."


def paid_notice(user: users.User) -> str:
    return (f"✅ <b>Payment received!</b>\n\n{plan_line(user)}: {plan_gives(user.plan)}."
            + ("\nAdd profiles — /settings." if user.allows.profiles > 1 else ""))


def ending_notice(user: users.User) -> str:
    free = plan_name(users.DEFAULT_PLAN)
    return (f"⏳ Your <b>{plan_name(user.plan)}</b> plan ends on {_day(user.paid_until or 0)}. "
            f"Then — {free}: {plan_gives(users.DEFAULT_PLAN)}.\nRenew with the button below.")


def ended_notice(plan: str) -> str:
    free = plan_name(users.DEFAULT_PLAN)
    return (f"Your <b>{plan_name(plan)}</b> plan has ended; you're on {free} now: "
            f"{plan_gives(users.DEFAULT_PLAN)}. Get it back with the button below.")


def capped_notice(daily: int) -> str:
    return (f"The {plan_name(users.DEFAULT_PLAN)} plan has {daily} "
            f"{plural(daily, 'card', 'cards')} a day, and today's are used up: nothing new "
            "that fits until tomorrow. On Plus — everything, instantly.")


# --- a group's feed: the Team plan ------------------------------------------

TAKE_BUTTON = "🙋 I'll take it"
TAKE_ON = "It's yours — the others can see that. Tap again to let it go"
TAKE_OFF = "Let go — the card is free again"
TAKE_FREE = "The card is free already — updated"
TAKE_MINE = "It's yours already — updated"
TAKE_GONE = "it can no longer be taken"
TAKE_DM = "“I'll take it” only works in a group"


def taken_button(name: str) -> str:
    return f"✋ Taken: {name[:24]}"


def taken_line(name: str) -> str:
    return f"✋ <b>Taken: {html.escape(name)}</b>"


def take_held(name: str) -> str:
    return f"Taken already: {name[:48]}. Only whoever took it can let it go"


TEAM_BUTTON = "👥 Team for a group"
GROUPS_BUTTON = "👥 My groups"
GROUP_ADD = "➕ Add to a group"
GROUP_RENEW = "💳 Renew Team"
GROUP_OPEN = "👥 Open the group"
TO_GROUPS = "← My groups"
GROUP_SETTINGS = "⚙️ Set up the group's feed"
NEW_GROUP = "⏳ New group"


def _title(group: users.User) -> str:
    return f"“{html.escape(group.name)}”" if group.name else "a new group"


def team_screen(has_groups: bool) -> str:
    terms = _group_terms()
    plan = terms[0][0] if terms else users.DEFAULT_PLAN
    prices = " · ".join(buy_button(p, m).split(" · ")[1] for p, m in terms)
    return "\n".join([
        f"<b>👥 {plan_name(plan)} — a feed into a Telegram group</b>", "",
        f"Cards come to a group instead of your DM: {plan_gives(plan)}. Whoever taps "
        f"“{TAKE_BUTTON}” first takes the gig — the others see who.",
        "One person pays — the group's owner, a price per group. Your own plan doesn't "
        "change.", "",
        f"<b>Price:</b> {prices}", "",
        "1. Pay with the button below.",
        f"2. Tap “{GROUP_ADD}” and pick the group — the link works once.",
        "3. I'll set the group's feed up like your first profile right away. You and the "
        f"group's admins can change it — in “{GROUPS_BUTTON}”.",
        *(["", f"To renew a group you have — “{GROUPS_BUTTON}”."] if has_groups else []),
    ])


_GROUP_STATES = (
    (lambda g: not g.allows.group, "Team ended",
     "⏹ <b>Team has ended</b> — no cards go to the group"),
    (lambda g: not g.set_up, "bot not added yet",
     f"⏳ <b>The bot isn't in the group yet</b> — add it with “{GROUP_ADD}”"),
    (lambda g: not g.present, "bot removed",
     "📵 <b>The bot was removed from the group</b> — no cards go there. Add it again"),
    (lambda g: not g.can_post, "bot can't post",
     "🔇 <b>The bot can't post in the group</b> — let it send messages "
     "and write /settings in the group"),
)


def group_state(group: users.User, short: bool = False) -> str:
    for off, word, line in _GROUP_STATES:
        if off(group):
            return word if short else line
    return "feed is on" if short else "🟢 The feed goes to the group"


def group_plan_line(group: users.User) -> str:
    if not group.allows.group:
        return f"💳 The Team plan has ended — “{GROUP_RENEW}” below"
    return plan_line(group)


def group_head(group: users.User) -> str:
    plan = (group_plan_line(group) if group.allows.group
            else f"To bring the feed back — “{GROUP_RENEW}” below")
    return f"<b>👥 Group {_title(group)}</b>\n{group_state(group)}\n{plan}"


def group_button(group: users.User) -> str:
    if not group.set_up:
        return NEW_GROUP
    mark = "🟢" if group.gets_cards else "⏸"
    label = f"{mark} {group.name or 'Group'}"
    return label if len(label) <= 34 else label[:33] + "…"


def groups_screen(groups: list[users.User]) -> str:
    lines = [f"<b>{GROUPS_BUTTON}</b>", ""]
    if not groups:
        lines.append("No groups yet. Team is a feed of gigs and jobs into a Telegram group, "
                     f"with “{TAKE_BUTTON}” on every card.")
        return "\n".join(lines)
    for g in groups:
        when = f" until {_day(g.paid_until)}" if g.paid_until and g.allows.group else ""
        lines.append(f"• {_title(g)}{when} — {group_state(g, short=True)}")
    lines += ["", "Open a group to change its feed or renew it."]
    return "\n".join(lines)


def group_plans_screen(group: users.User, offered: bool = True) -> str:
    terms = _group_terms()
    plan = terms[0][0] if terms else users.DEFAULT_PLAN
    head = [f"<b>💳 Team for the group {_title(group)}</b>", group_plan_line(group), ""]
    if not offered:
        return "\n".join([*head, "The plan has no end date — nothing to renew."])
    prices = " · ".join(buy_button(p, m) for p, m in terms)
    return "\n".join([
        *head, f"{plan_name(plan)}: {plan_gives(plan)}.", f"<b>Price:</b> {prices}", "",
        "Payment is in crypto. The term adds to the current one; your own plan doesn't change.",
    ])


def team_paid_notice(group: users.User) -> str:
    head = f"✅ <b>Payment received!</b> Team for the group {_title(group)}"
    if group.set_up:
        return f"{head} until {_day(group.paid_until or 0)}."
    return (f"✅ <b>Payment received!</b> Team until {_day(group.paid_until or 0)}.\n\n"
            f"Now add me to the group with “{GROUP_ADD}” — the link works once. I'll set "
            "the group's feed up like your first profile right away; change it in "
            f"“{GROUPS_BUTTON}”.")


def group_bound_notice(group: users.User) -> str:
    return (f"✅ The group {_title(group)} is connected — cards will go there. I set its "
            f"feed up like your first profile; to change it — “{GROUP_OPEN}”.")


def group_removed_notice(group: users.User) -> str:
    return (f"📵 I was removed from the group {_title(group)} — no cards go there. To bring "
            "them back, add me to the group again; the Team term keeps running meanwhile.")


def group_muted_notice(group: users.User) -> str:
    return (f"🔇 I'm not allowed to post in the group {_title(group)} — no cards go there. "
            "Let the bot send messages, then write /settings in the group — "
            "its answer tells me I can post again.")


def group_back_notice(group: users.User) -> str:
    if not group.allows.group:
        return (f"I can post in the group {_title(group)} again, but its Team has ended — "
                f"no cards go there. To bring them back — “{GROUP_RENEW}”.")
    return f"🟢 I can post in the group {_title(group)} again — cards go there once more."


def group_ending_notice(group: users.User) -> str:
    return (f"⏳ Team for the group {_title(group)} ends on {_day(group.paid_until or 0)}: "
            "after that, cards stop coming there. Renew with the button below.")


def group_ended_notice(group: users.User) -> str:
    return (f"Team for the group {_title(group)} has ended — no more cards go there. "
            "Get it back with the button below.")


GROUP_ENDED = ("⏹ The Team plan has ended — no more cards here. The owner can renew it: "
               f"in a DM with the bot, /settings → “{GROUPS_BUTTON}” → “{GROUP_RENEW}”.")
GROUP_HOW = ("👋 Hi! A feed of gigs and jobs is connected to a group in a DM with me: "
             f"/tariff → “{TEAM_BUTTON}”. After payment you get a link that adds me to "
             "the group.")
GROUP_BOUND = ("✅ <b>The feed is connected</b>: gigs and jobs will come here. "
               f"“{TAKE_BUTTON}” on a card takes the gig: whoever taps first has it, and "
               "the others see who. The owner and the group's admins set the feed up — "
               "/settings.")
GROUP_TOKEN_USED = ("This link is used up or wrong. The owner gets a new one: "
                    f"/tariff → “{TEAM_BUTTON}” in a DM with me.")
GROUP_ALREADY = "The feed is connected to this group already. Who sets it up — /settings."
GROUP_GONE = ("This group is no longer yours: its owner and the group's admins set "
              "its feed up")
GROUP_NOT_ADDED = f"Add the bot to the group first — the “{GROUP_ADD}” button"
GROUP_PAY_OWNER = "The group's owner pays for it"
GROUP_CHECK_FAILED = "Couldn't ask Telegram whether you're an admin of the group. Try again"


def group_who(group: users.User, owner: users.User | None) -> str:
    name = html.escape(owner.name) if owner and owner.name else "the owner"
    return (f"This group's feed is set up by {name} (the owner) and the group's admins — "
            f"in a DM with me, with the button below. {group_state(group)}.")


# --- answers to the commands -------------------------------------------------

PAUSED = ("⏸ <b>Feed is paused</b>: no cards are coming, your settings are kept. What "
          "turns up during the pause won't come later.\n"
          "The bot's rare news will still come; to get nothing at all — /stop.\n"
          "To turn it on — /resume.")
ALREADY_PAUSED = "The feed is paused already. To turn it on — /resume."
PAUSE_WHEN_STOPPED = "⏹ The feed is stopped already — nothing is coming. To turn it on — /resume."
RESUMED = ("▶️ <b>Feed is on again</b> — I'm sending new gigs and jobs that fit your "
           "settings.")
ALREADY_ON = "The feed is on already. To change your settings — /settings."
STOPPED = ("⏹ OK, I won't send anything more — no cards, no bot news. "
           "Your settings are kept; to come back — /resume.")
ALREADY_STOPPED = "I'm not sending anything already. To come back — /resume."
STOPPED_NEW = "⏹ OK, I won't send anything more. To come back and set up your feed — /start."
ALREADY_STOPPED_NEW = "I'm not sending anything already. To set up your feed — /start."
NOT_SET_UP = "Your feed isn't set up yet — it takes a minute: tap the button below or /start."
WELCOME_BACK = "👋 <b>Welcome back! Your feed is on again.</b>"
WELCOME_BACK_PAUSED = ("👋 <b>Welcome back! Your feed is still paused</b>: it was paused "
                       f"before /stop. To turn it on — the “{RESUME}” button below.")
DM_ONLY = "This works in a DM — write /start to me there. /help — what I can do."
ADMIN_ONLY = "This command is for admins only. /help — what everyone can use."
BAN_ADMINS_ONLY = "Only admins can block authors."
OLD_TEXT_LINK = ("This link no longer works: I don't send a post's text separately any "
                 f"more. Open the post with “{POST_BUTTON}” on the card.")
BANNED = "Access to the bot is closed."


def banned_notice(team: list[str]) -> str:
    return BANNED + (f" If this is a mistake, write to {contacts(team)}." if team else "")


_UNKNOWN_TEXT = "I only understand the buttons and the commands in the menu."
_UNKNOWN_COMMAND = "I don't have that command."
_UNKNOWN_WHERE = ("/settings — settings, /me — stats, /help — what I can do, "
                  "/support — write to a person.")
_UNKNOWN_OFF = {
    PAUSED_STATE: f"{STATUS_PAUSED}. Turn it on with the button below or /resume.",
    STOPPED_STATE: f"{STATUS_STOPPED}. Turn it on with the button below or /resume.",
}
_UNKNOWN_ON = f"{STATUS_ON} — I'll send anything new as soon as I find it."


def unknown(state: str = ON, command: bool = False) -> str:
    lead = _UNKNOWN_COMMAND if command else _UNKNOWN_TEXT
    return f"{_UNKNOWN_OFF.get(state, _UNKNOWN_ON)}\n\n{lead}\n{_UNKNOWN_WHERE}"


def invitation() -> str:
    return (
        "👋 <b>I've been updated!</b>\n\n"
        "The old shared feed is off — now everyone has their own: only the gigs "
        f"and jobs of your niches ({_niche_list()}), with filters by budget, "
        "salary, work format and country.\n\n"
        "Nothing will come until you set it up. "
        f"Setup takes a minute, and the first {users.TRIAL_DAYS} days are free."
    )


# --- the card ----------------------------------------------------------------

UNTITLED = {"order": "Gig", "vacancy": "Job"}
CARD_SECTIONS = {"order": "📝 Gig", "vacancy": "💼 Job"}
NO_BUDGET = "💰 Budget not given"


def per_month(usd: int) -> str:
    """«≈ $3,200/mo»."""
    return f"≈ {money(usd)}/mo"


WORK_FORMATS = {"remote": "🏠 remote", "office": "🏢 office", "hybrid": "🔀 hybrid"}
ORIGINAL = "📄 <i>The post:</i>"
# The bot's clock on a card, when it is Moscow's (telegram._zone).
MOSCOW = "MSK"
# A platform a card names, where English has its own word for it.
CARD_PLATFORMS = {"boards": "Job boards", "mail": "Mail"}


def reposts(more: int, links_html: list[str]) -> str:
    rest = more - len(links_html)
    return (f"🔁 Also in {more} {plural(more, 'place', 'places')}: "
            + " · ".join(links_html) + (f" +{rest}" if rest > 0 else ""))


PRIVATE_CHAT = "private chat"
PRIVATE_POST = "🔒 <i>A private chat: the post opens only if you're a member</i>"
TITLE_ONLY = "📭 <i>Only the title — the description is behind the button below</i>"
PITCH_BUTTON = "📨 Applied"
PITCHED_BUTTON = "✅ Applied"

PITCH_ON = "Marked: you applied. Only you can see it. Tap again to undo."
PITCH_OFF = "Mark removed"
PITCH_ALREADY_ON = "Marked already — card updated"
PITCH_ALREADY_OFF = "Not marked already — card updated"


def order_gone(days: int, cannot: str = "the mark can no longer be changed") -> str:
    return f"This card is older than {days} {plural(days, 'day', 'days')} — {cannot}."


# --- after setup -------------------------------------------------------------

def sample_head(n: int, total: int) -> str:
    cards = f"{n} {plural(n, 'card', 'cards')}"
    if total > n:
        found = (f"👇 Here {'is the newest card' if n == 1 else f'are the {n} newest cards'} "
                 f"for your settings — the last day had {total} in all.")
    else:
        found = f"👇 Here's what turned up for your settings over the last day: {cards}."
    return (f"{found}\n\n“{POST_BUTTON}” leads to the gig or the job, and “{PITCH_BUTTON}” "
            "is a mark for yourself that you've applied.")


def sample_none(hidden: int) -> str:
    lead = "🔎 Nothing turned up for your settings over the last day."
    if hidden:
        return (f"{lead} Your filters hid {hidden} more {plural(hidden, 'card', 'cards')} — "
                "you can loosen them in /settings. I'll send anything new as soon as I find it.")
    return (f"{lead} That's normal: I'll send anything new as soon as I find it. Want more? "
            "Add niches or areas in /settings.")


# --- /me ---------------------------------------------------------------------

PLACES = {
    "telegram": ("💬", "Telegram"),
    "reddit": ("👽", "Reddit"),
    "hn": ("🟧", "Hacker News"),
    "boards": ("📋", "Job boards"),
    LINKEDIN: ("🟦", "LinkedIn"),
    "mail": ("📬", "Forums"),
}

ME_HEAD = "📊 <b>Your stats</b>"
ME_OFF = {
    PAUSED_STATE: f"{STATUS_PAUSED}. Turn it on with the button below or /resume.",
    STOPPED_STATE: f"{STATUS_STOPPED}. Turn it on with the button below or /resume.",
}
ME_EMPTY = ("No cards yet: I'll send one as soon as I find a gig or a job that fits your "
            "settings. To change them — /settings.")
ME_EMPTY_OFF = "No cards yet."
ME_NO_MARKS = (f"Tap “{PITCH_BUTTON}” under a card once you've applied — "
               "and your applications will be counted here.")
ME_OVERLAP = "<i>A card can be in two niches at once, so they add up to more.</i>"
KEPT_ASK = f"To loosen the filters — the “{SETTINGS}” button below."


def me_html(spans: list[tuple[int, dict[str, int]]], kept: dict[str, int] | None = None,
            settings: users.Settings | None = None, state: str = ON) -> str:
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
    return "\n".join(lines)


def numbers_lines(spans: list[tuple[int, dict[str, int]]]) -> list[str]:
    lines = ["", "<b>Cards received</b>"]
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
        return "Today"
    if days == ME_ALL:
        return "All time"
    return f"Last {days} {plural(days, 'day', 'days')}"


def _marked(cards: int, pitched: int) -> str:
    if not pitched:
        return ""
    share = (f" ({round(100 * pitched / cards)}%)"
             if pitched <= cards and cards >= ME_SHARE_FROM else "")
    return f" · 📨 Applications: {pitched}{share}"


def _breakdown(days: int, numbers: dict[str, int]) -> list[str]:
    lines = [f"<b>What came in the {_span_title(days).lower()}</b>"]
    sections = [f"{icon} {name} {numbers[f'cards:{key}']}"
                + (f" (📨 {marks})" if (marks := numbers.get(f"pitched:{key}")) else "")
                for key, (icon, name, _) in SECTIONS.items() if numbers.get(f"cards:{key}")]
    if sections:
        lines.append(" · ".join(sections))
    found = [(f"{n.icon} {n.en}", numbers[f"cards:niche:{n.key}"])
             for n in catalog.CATALOG if numbers.get(f"cards:niche:{n.key}")]
    if found:
        lines.append("Niches: " + " · ".join(f"{name} {count}" for name, count in found))
        if sum(count for _, count in found) > numbers.get("cards", 0):
            lines.append(ME_OVERLAP)
    places = [f"{icon} {name} {numbers[f'cards:src:{key}']}"
              for key, (icon, name) in PLACES.items() if numbers.get(f"cards:src:{key}")]
    if places:
        lines.append("From: " + " · ".join(places))
    return lines


def kept_lines(kept: dict[str, int], s: users.Settings | None) -> list[str]:
    named = s is not None
    s = s or users.Settings()
    out_formats = ", ".join(format_name(f)[1] for f in facts.WORK_FORMATS
                            if f in s.exclude_formats)
    out_markets = ", ".join(m.en for m in users.MARKETS if s.leaves_out(m))
    out_places = ", ".join(name for key, (_, name) in PLACES.items() if key in s.exclude_places)
    rows = [
        (kept.get("place", 0), "📡 source" + (f": {out_places}" if out_places else "")),
        (kept.get("budget", 0),
         f"💰 budget under {money(s.min_budget_usd) if named else 'the minimum'}"),
        (kept.get("no_budget", 0), "💰 budget not given"),
        (kept.get("salary", 0),
         f"💵 salary under {money(s.min_salary_usd) + ' a month' if named else 'the minimum'}"),
        (kept.get("no_salary", 0), "💵 salary not given"),
        (kept.get("format", 0), "🏠 work format" + (f": {out_formats}" if out_formats else "")),
        (kept.get("country", 0) + kept.get("currency", 0),
         "🌍 country or its currency" + (f": {out_markets}" if out_markets else "")),
    ]
    total = sum(n for n, _ in rows)
    if not total:
        return []
    week = f"{KEPT_DAYS} {plural(KEPT_DAYS, 'day', 'days')}"
    return [f"🔎 <b>Over the last {week}, filters hid {total} "
            f"{plural(total, 'card', 'cards')}:</b>",
            *(f"{label} — {n}" for n, label in rows if n)]


def plural(n: int, one: str, many: str) -> str:
    """The English form for `n`: 1 card, 2 cards."""
    return one if abs(n) == 1 else many


# --- the command menu and /help ----------------------------------------------

COMMANDS = (
    ("start", "set up the feed"),
    ("settings", "settings: sections, niches, filters"),
    ("me", "stats: cards and applications"),
    ("tariff", "plan and payment"),
    ("pause", "pause: no cards come"),
    ("resume", "turn the feed back on"),
    ("stop", "send nothing, not even the bot's news"),
    ("support", "support: write to a person"),
    ("help", "what I can do"),
)
GROUP_COMMANDS = (("settings", "who sets up the group's feed"), ("help", "what I can do"))


# --- support -------------------------------------------------------------------

SUPPORT = "🛟 Support"


def contacts(handles: list[str]) -> str:
    """«@a or @b»."""
    named = [f"@{h}" for h in handles]
    return " or ".join([", ".join(named[:-1]), named[-1]] if len(named) > 2 else named)


def support_button(handle: str) -> str:
    return f"Write to @{handle}"


def support_screen(handles: list[str]) -> str:
    team = "\n".join(f"@{html.escape(h)}" for h in handles)
    return (
        "<b>Support</b>\n\n"
        "The bot's team:\n"
        f"{team}\n\n"
        "<b>Write if</b>\n"
        "• something doesn't work or cards don't come\n"
        "• what comes isn't what you need\n"
        "• you need a niche or a platform that isn't here\n"
        "• you have a question or an idea\n\n"
        "Say what happened and attach a screenshot — that's quicker to sort out.\n\n"
        "<b>These are our only accounts.</b> We never ask you for payment in a chat, for "
        "passwords, Telegram codes or access to your account. If someone writes in our "
        "name and asks for that, it's a scammer — don't reply."
    )


def support(handles: list[str]) -> str:
    return (f"<p>A question, or a niche that isn't here? Write to "
            f"{html.escape(contacts(handles))} — a person answers. More — /support.</p>")


def help_html(commands: list[str], team: list[str]) -> str:
    return (
        "<h3>🤖 What I can do</h3>"
        f"<p>I send fresh gigs and jobs for freelancers: {_niche_list()}. "
        f"I read {READS} and filter out ads, CVs, spam and unpaid work.</p>"
        "<h4>Two sections</h4>"
        + _ul([f"<b>{icon} {name}</b> — {about}" for icon, name, about in SECTIONS.values()])
        + "<p>What to send is up to you — in /settings, by profiles: a profile is a section, "
        "a niche and filters (minimum budget and salary, work format, countries).</p>"
        "<h4>Buttons under a card</h4>"
        + _ul([
            f"<b>{POST_BUTTON}</b> — the gig or the job where it was posted",
            (f"<b>{PITCH_BUTTON}</b> — a mark for yourself that you've applied: "
             "only you see it, and tapping again removes it"),
            (f"<b>{TAKE_BUTTON}</b> — in a group on the Team plan: take the gig; whoever "
             "taps first has it, the others see who, and only they can let it go"),
        ])
        + "<h4>Commands</h4>" + _ul(commands)
        + "<p>A pause stops only the cards: what turns up meanwhile won't come later. "
        "/stop is for good: not even the bot's news comes until you're back.</p>"
        + support(team)
        + "<h4>Plans</h4>"
        + _ul([f"<b>{plan_name(p)}</b> — {plan_gives(p)}"
               + (f", ${users.PRICES[(p, 1)]} a month" if (p, 1) in users.PRICES else "")
               for p in users.PLANS])
        + f"<p>The first {users.TRIAL_DAYS} days on {plan_name(users.TRIAL_PLAN)} are free. "
        "To change your plan — /tariff.</p>"
    )
