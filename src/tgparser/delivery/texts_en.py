"""Everything the bot says to its users, in English: texts.py's words, name for
name. A name defined here is what `texts.NAME` gives while the reader's
language is English (texts._Texts); a name left out comes from texts.py in
Russian - the owner's view and /broadcast, which only admins read, are left
out on purpose. Why a screen says what it says is told in texts.py, beside the
Russian, and not repeated here: this file holds the words alone, and every
function keeps the branches, the tags and the signature of the one it words.

English, short, to “you”, one question per screen. One word for one thing:
a “card” is the bot's message about a gig or a job and a “post” the original
it leads to; a “gig” is one-off work and a “job” a staff position; the “feed”
is the cards coming, on, “paused” or “stopped”; the bot “sends”; a niche has
“areas”; a filter is a “filter”, and a press of “Applied” is an “application”;
a “private chat” is the reader's own with the bot, and a chat only its members
can open a “closed” one.
Niches and countries are named here (NICHE_NAMES, MARKET_NAMES), by the keys
of their catalogs: tests/test_lang.py fails when one is added there and not
here.
"""

import html
from collections.abc import Collection, Iterable
from datetime import datetime

from ..core import config, facts, users
from ..core import niches as catalog
from ..core.match import PLAN
# What has no words in it is texts.py's own, so the two languages cannot drift
# apart on a mark, a number or a state's key.
from .texts import (  # noqa: F401 - the public ones are read through this module too
    CHOSEN,
    KEPT_DAYS,
    LEFT_OUT,
    LINKEDIN,
    ME_ALL,
    ME_DAYS,
    ME_SHARE_FROM,
    ME_TODAY,
    ON,
    PAUSED_STATE,
    SAMPLE_HOURS,
    STOPPED_STATE,
    UNCAPPED,
    _applies,
    _clock,
    _crypto,
    _group_terms,
    _lowered,
    _stars,
    _ul,
    checked,
    feed_state,
    money,
    part,
    plan_name,
    stars_sum,
)


def _plural(n: int, one: str, many: str) -> str:
    """The English form for `n`: 1 card, 2 cards."""
    return one if abs(n) == 1 else many


# --- the sections, as every screen names them --------------------------------

SECTIONS = {
    "order": ("📝", "Gigs", "one-off work: a project, a task, hourly pay"),
    "vacancy": ("💼", "Jobs", "a staff position"),
}

# A niche's name and a sub-niche's, by their keys, which are unique across the
# catalog. A sub-niche's stays within 32 characters: its button gains “✅ ”.
NICHE_NAMES: dict[str, str] = {
    "dev": "Development",
    "frontend": "Frontend",
    "backend": "Backend",
    "fullstack": "Full stack",
    "mobile": "Mobile apps",
    "desktop": "Desktop",
    "gamedev": "Game dev",
    "bots": "Bots",
    "automation": "Automation and integrations",
    "cms": "CMS and no-code sites",
    "shops": "Online stores",
    "erp": "CRM and ERP systems",
    "web3": "Web3",
    "devops": "DevOps and servers",
    "security": "Security",
    "qa": "QA and testing",
    "embedded": "Embedded and IoT",
    "ai": "AI and LLMs",
    "ml": "ML and data science",
    "parsing": "Web scraping",
    "data": "Data and BI",
    "lead": "Tech leads, architects",
    "design": "Design",
    "uiux": "UI/UX and interfaces",
    "webdesign": "Web design",
    "brand": "Logos and brand identity",
    "graphics": "Graphics and social media",
    "adcreative": "Ad creatives",
    "covers": "Covers, thumbnails",
    "packaging": "Print and packaging",
    "presentations": "Presentations",
    "marketplace": "Marketplace listings",
    "illustration": "Illustration",
    "gameart": "Game art",
    "video": "Video",
    "editing": "Editing",
    "shorts": "Short vertical videos",
    "youtube": "YouTube and long videos",
    "podcasts": "Podcasts",
    "videoads": "Ads and UGC",
    "aivideo": "AI video",
    "motion": "Motion design",
    "animation": "Animation",
    "vfx": "VFX and colour",
    "filming": "Filming",
    "three_d": "3D graphics",
    "models3d": "Modelling",
    "assets3d": "Game assets",
    "chars3d": "Characters",
    "viz3d": "Renders and visualization",
    "interior3d": "Interiors and architecture",
    "anim3d": "3D animation",
    "print3d": "3D printing",
    "cad": "CAD and drawings",
    "crypto": "Web3",
    "contracts": "Smart contracts and blockchain",
    "web3_dev": "Engineering",
    "growth": "Marketing and growth",
    "community": "Community and moderation",
    "bizdev": "BD and sales",
    "research": "Research and analytics",
    "web3_trading": "Trading",
    "web3_product": "Product and projects",
    "web3_support": "Support",
    "web3_legal": "Legal and compliance",
    "web3_finance": "Finance",
    "web3_hr": "HR and recruiting",
    "operations": "Operations and other",
}

# A country's name, by Market.country.
MARKET_NAMES: dict[str, str] = {
    "RU": "Russia",
    "BY": "Belarus",
    "UA": "Ukraine",
    "KZ": "Kazakhstan",
    "UZ": "Uzbekistan",
    "IN": "India",
    "PK": "Pakistan",
    "BD": "Bangladesh",
    "NG": "Nigeria",
    "PH": "Philippines",
    "ID": "Indonesia",
    "VN": "Vietnam",
    "EG": "Egypt",
    "TR": "Turkey",
    "BR": "Brazil",
    "US": "USA",
    "CA": "Canada",
    "GB": "UK",
    "AU": "Australia",
}


# A region's name, by Region.key.
REGION_NAMES: dict[str, str] = {
    "us": "USA",
    "ca": "Canada",
    "eu": "Europe",
    "cis": "CIS",
    "asia": "Asia",
    "mena": "Middle East",
    "latam": "Latin America",
    "africa": "Africa",
    "oceania": "Australia and Oceania",
}


def _niche_list() -> str:
    """“💻 development, 🎨 design, 🎬 video”, from the catalog."""
    return ", ".join(f"{n.icon} {_lowered(niche_label(n.key))}" for n in catalog.CATALOG)


def niche_label(key: str, sub: str | None = None) -> str:
    """A niche's name, or one of its sub-niches', by their keys; the key
    itself for one that has no name here, so an old card still draws."""
    return NICHE_NAMES.get(sub or key, sub or key)


def tags(niches: object) -> str:
    """A card's niche line: “💻 Development: Bots”, a niche per part."""
    return catalog.tags(niches, niche_label)


# --- buttons -----------------------------------------------------------------

START = "🚀 Set up the feed"
POST_BUTTON = "🔗 Open post"
BACK = "← Back"
NEXT = "Next →"
DONE = "✅ Done"
PART_DONE = "Done"
PART_TO_SUMMARY = "← To review"
TO_SUBS = "Areas →"
SETTINGS = "⚙️ Settings"
STATS = "📊 Stats"
PAUSE = "⏸ Pause feed"
RESUME = "▶️ Turn feed on"
ALL_SUBS = "All areas"
ALL_FORMATS = "Any format"
NO_BUDGET_SHOW = "No budget - send"
NO_BUDGET_HIDE = "No budget - don't send"
NO_SALARY_SHOW = "No salary - send"
NO_SALARY_HIDE = "No salary - don't send"
PARTS = {"sec": "🗂 Sections", "nic": "🧩 Niches", "bud": "💰 Budget", "sal": "💵 Salary",
         "fmt": "🏠 Work format", "mkt": "🌍 Countries", "reg": "🛂 My region",
         "src": "📡 Sources"}


def section_button(key: str, chosen: bool) -> str:
    icon, name, _ = SECTIONS[key]
    return f"{CHOSEN if chosen else icon} {name}"


def niche_button(niche: catalog.Niche, chosen: bool) -> str:
    return f"{CHOSEN if chosen else niche.icon} {niche_label(niche.key)}"


def budget_button(amount: int) -> str:
    """Three to a row: “$300”, or “Any”."""
    return money(amount) if amount else "Any"


def salary_button(amount: int) -> str:
    return money(amount) if amount else "Any"


def format_name(key: str) -> tuple[str, str]:
    """A work format's icon and its name, as a card writes them
    (WORK_FORMATS): “🏠”, “remote”."""
    icon, _, name = WORK_FORMATS[key].partition(" ")
    return icon, name


def format_button(key: str, wanted: bool) -> str:
    icon, name = format_name(key)
    return f"{CHOSEN if wanted else icon} {name.capitalize()}"


def market_button(m: users.Market, left_out: bool) -> str:
    return f"{LEFT_OUT if left_out else m.flag} {market_name(m)}"


def region_button(r: users.Region, chosen: bool) -> str:
    return f"{CHOSEN if chosen else r.icon} {REGION_NAMES[r.key]}"


def place_button(place: str, left_out: bool) -> str:
    icon, name = PLACES[place]
    return f"{LEFT_OUT if left_out else icon} {name}"


def market_name(m: users.Market) -> str:
    """“Russia (₽)”: a country and its currency, one choice; “USA” alone."""
    name = MARKET_NAMES[m.country]
    return f"{name} ({m.sign})" if m.sign else name


# --- the screens -------------------------------------------------------------

READS = "Telegram chats, Reddit, Hacker News, LinkedIn and industry forums"
# How far back the first cards are looked for, as every screen that promises
# them says it.
_LAST_DAY = f"the last {SAMPLE_HOURS} hours"


def greeting() -> str:
    return (
        "👋 <b>Hi! I look for fresh gigs and jobs for freelancers and send them "
        "as soon as I find them.</b>\n\n"
        f"I read {READS} and filter out ads, CVs and spam.{_closed_after()}\n\n"
        f"Niches: {_niche_list()}.\n\n"
        f"🎁 The first {users.TRIAL_DAYS} days are a free {plan_name(users.TRIAL_PLAN)} trial: "
        f"{_feed(users.TRIAL_PLAN)}. {_after_trial(users.TRIAL_PLAN)}.\n\n"
        f"Setup takes a minute - and I'll send what I found in {_LAST_DAY} right away."
    )


def step(n: int, total: int, title: str) -> str:
    """A setup screen's heading: where in the setup it is, and its question."""
    return f"<b>Step {n} of {total} · {title}</b>"


TITLES = {
    "sec": "What should I send?",
    "nic": "Which niche?",
    "bud": "What's the minimum budget?",
    "sal": "What's the minimum monthly salary?",
    "fmt": "Which work format?",
    "mkt": "Which countries to exclude?",
    "reg": "Where do you live?",
    "src": "Which sources to exclude?",
}


def sections_body() -> str:
    lines = [f"{icon} <b>{name}</b> - {about}." for icon, name, about in SECTIONS.values()]
    return "\n".join(lines) + ("\n\nPick one. Need both gigs and jobs? You can add the other "
                               f"one in /settings, on the {plan_name(users.more_profiles(1)[0][1])} plan.")


NICHES_BODY = "One niche per profile. You'll pick the areas inside it next."


def sub_title(niche: catalog.Niche, n: int, of: int) -> str:
    """“💻 Development”, and “(1 of 2)” when more than one niche is chosen."""
    return f"{niche.icon} {niche_label(niche.key)}" + (f" ({n} of {of})" if of > 1 else "")


SUBS_BODY = (f"Which areas? Select the ones you need - or leave “{ALL_SUBS}” "
             "to get everything in this niche.")

BUDGET_BODY = ("Pick a minimum - I won't send cheaper gigs. I convert everything to dollars "
               "and count an hourly rate as a month of work (160 hours): $20/hour = $3 200.\n\n"
               "And if no budget is stated - send it?")

SALARY_BODY = ("Pick a minimum - I won't send jobs that pay less. I convert everything "
               "to dollars a month: other currencies, and hourly or yearly rates too.\n\n"
               "And if no salary is stated - send it? Nearly all LinkedIn jobs "
               "are like that.")

FORMATS_BODY = (f"Select the ones you need - or leave “{ALL_FORMATS}”. Jobs that state "
                "no format come either way.")

MARKETS_BODY = ("Select a country - and I won't send gigs and jobs that come "
                "from there or pay in its currency (in brackets). The dollar is never "
                "left out: it is paid all over the world.")

REGIONS_BODY = ("Select your region - and I won't send gigs and jobs that take only "
                "people who live elsewhere: “US only”, “EU residents only”. Everything "
                "else comes as before.\n\n"
                "CIS is Russia, Belarus, Kazakhstan, Central Asia and the Caucasus; Ukraine "
                "and Moldova are in Europe, Turkey and Egypt in the Middle East.")
ANY_REGION = "Don't hide"

PLACES_BODY = ("Select a source - and I won't send gigs and jobs from there. "
               "At least one has to stay.")

SUMMARY_HEAD = "<b>Almost done! Review your choices:</b>"
SUMMARY_FILTERS = ("<b>Filters</b> - set them now with the buttons below "
                   "or later in /settings:")
SUMMARY_ASK = f"Tap “Done” - I'll send what I found in {_LAST_DAY} right away."
RESUME_SETUP = "👋 Let's carry on: your choices are saved - review them and tap “Done”."

DONE_TEXT = (
    "🎉 <b>Done, the feed is on!</b>\n\n"
    f"I'll now send what I found in {_LAST_DAY}, and anything new "
    "as soon as I find it.\n\n"
    "/settings - change the settings\n"
    "/me - your stats\n"
    "/tariff - your plan\n"
    "/pause - pause the feed\n"
    "/help - what I can do"
)


def done_text(user: users.User) -> str:
    """“Done”: the feed is on, and the plan it is on - the trial, the first
    time, called one, with that nothing is owed and what comes after - and,
    while Pro is everyone's (users.PROMO_UNTIL), that Pro comes first."""
    if users.ends(user.plan) and user.paid_until is not None and user.promoted:
        return (f"{DONE_TEXT}\n\n🎁 <b>{plan_name(users.PROMO_PLAN)}</b> until {PROMO_ENDS}, "
                f"then a free <b>{plan_name(user.plan)}</b> trial until "
                f"{_day(user.paid_until)}. You don't need to pay anything. "
                f"{_after_trial(user.plan)} - /tariff.")
    if users.ends(user.plan) and user.paid_until is not None:
        return (f"{DONE_TEXT}\n\n🎁 Free <b>{plan_name(user.plan)}</b> trial until "
                f"{_day(user.paid_until)}. You don't need to pay anything. "
                f"{_after_trial(user.plan)} - /tariff.")
    return f"{DONE_TEXT}\n\n{plan_line(user)}"


MENU_HEAD = "<b>⚙️ Settings</b>"
MENU_ASK = "What would you like to change?"

STATUS_ON = "🟢 The feed is on"
STATUS_PAUSED = "⏸ <b>The feed is paused</b> - no cards are coming"
STATUS_STOPPED = "⏹ <b>The feed is stopped</b> - nothing is coming"


def status(user: users.User) -> str:
    """The menu's second line: the feed's state, in bold when it is off."""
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
    return "🗂 No sections chosen"


def _niche_lines(s: users.Settings) -> list[str]:
    lines = []
    for niche in s.chosen():
        subs = s.subs(niche.key)
        named = ("all areas" if subs == users.ALL
                 else ", ".join(niche_label(niche.key, sub) for sub in subs or ()))
        lines.append(f"{niche.icon} {niche_label(niche.key)}: {named}")
    return lines or ["🧩 No niches chosen"]


def _budget_line(s: users.Settings) -> str:
    if not s.min_budget_usd:
        return ("💰 Any budget, stated or not" if s.show_no_budget
                else "💰 Any budget, but only if stated")
    amount = money(s.min_budget_usd)
    return (f"💰 Budget from {amount} or not stated" if s.show_no_budget
            else f"💰 Budget from {amount}, only if stated")


def _salary_line(s: users.Settings) -> str:
    if not s.min_salary_usd:
        return ("💵 Any salary, stated or not" if s.show_no_salary
                else "💵 Any salary, but only if stated")
    amount = money(s.min_salary_usd)
    return (f"💵 Salary from {amount} a month or not stated" if s.show_no_salary
            else f"💵 Salary from {amount} a month, only if stated")


def _formats_line(s: users.Settings) -> str:
    wanted = [format_name(f)[1] for f in facts.WORK_FORMATS if f not in s.exclude_formats]
    if len(wanted) == len(facts.WORK_FORMATS):
        return "🏠 Work format: any"
    return f"🏠 Work format: {', '.join(wanted)}"


def _markets_line(s: users.Settings) -> str:
    out = [market_name(m) for m in users.MARKETS if s.leaves_out(m)]
    return f"🌍 Excluded countries: {', '.join(out) if out else 'none'}"


def _region_line(s: users.Settings) -> str:
    r = users.region(s.home_region)
    return f"🛂 My region: {REGION_NAMES[r.key] if r else 'not set'}"


def _places_line(s: users.Settings) -> str:
    out = [name for key, (_, name) in PLACES.items() if key in s.exclude_places]
    return f"📡 Excluded sources: {', '.join(out) if out else 'none'}"


def _chosen_lines(s: users.Settings) -> list[str]:
    """What a user asked for: their sections and every niche, a line each."""
    return [_sections_line(s), *_niche_lines(s)]


def _filter_lines_of(s: users.Settings, budget: bool, vacancy: bool,
                     markets: bool, places: bool = True) -> list[str]:
    """How it is narrowed: the budget, the salary and the work format, the
    countries and the places left out - each when it applies."""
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


def user_summary(user: users.User, places: bool = True) -> str:
    """A user's settings as their own menu shows them."""
    return summary(user.settings, *_applies(user), places)


def summary_screen(user: users.User, places: bool = True) -> str:
    """The setup's last screen: what was chosen, then the filters - set
    apart and said to be optional - and what “Done” brings."""
    s = user.settings
    lines = [SUMMARY_HEAD, "", *_chosen_lines(s)]
    if held := _filter_lines_of(s, *_applies(user), places):
        lines += ["", SUMMARY_FILTERS, *held]
    return "\n".join([*lines, "", SUMMARY_ASK])


# --- answers to a tap, shown for a moment on top of the chat ------------------

# One sentence, no full stop - a line over the chat, not a message.
NEED_SECTION = "Pick a section"
NEED_NICHE = "Pick a niche"
NICHE_GONE = "This niche is no longer chosen"
LAST_PLACE = "At least one source has to stay - bring another back first"
PAUSED_TOAST = "The feed is paused"
RESUMED_TOAST = "The feed is back on"
STOPPED_TOAST = "The feed is stopped - turn it on first"
STALE = "This button no longer works"


def section_toast(key: str, came: list[str], went: list[str]) -> str:
    """A profile's section changed in /settings, when that brings filters to
    the menu or takes them away (the parts' keys)."""
    if not came and not went:
        return ""
    said = [f"Section: {SECTIONS[key][1]}."]
    if came:
        said.append(f"Now in the settings: {', '.join(PARTS[x] for x in came)}.")
    if went:
        said.append(f"No longer there: {', '.join(PARTS[x] for x in went)}.")
    return " ".join(said)


def niches_off_toast(niches: list[catalog.Niche]) -> str:
    names = ", ".join(f"{n.icon} {niche_label(n.key)}" for n in niches)
    return f"A profile has one niche - turned off: {names}"


def niche_off_toast(niche: catalog.Niche) -> str:
    return f"{niche.icon} {niche_label(niche.key)}: niche turned off, its areas reset"


def market_toast(m: users.Market, left_out: bool) -> str:
    """A country ticked or unticked: the one screen where a tick takes away."""
    named = f"{MARKET_NAMES[m.country]} and {m.sign}" if m.sign else MARKET_NAMES[m.country]
    if left_out:
        return f"{LEFT_OUT} {named} - no longer sending"
    return f"{m.flag} {named} - sending again"


def region_toast(r: users.Region | None) -> str:
    """A region chosen, or none: what it now keeps back."""
    if r is None:
        return "Sending posts only for other regions again"
    return f"{r.icon} {REGION_NAMES[r.key]} - not sending posts only for other regions"


def place_toast(place: str, left_out: bool) -> str:
    icon, name = PLACES[place]
    if left_out:
        return f"{LEFT_OUT} {name} - no longer sending"
    return f"{icon} {name} - sending again"


# --- profiles ----------------------------------------------------------------

NEW_PROFILE = "➕ New profile"
DELETE_PROFILE = "🗑 Delete profile"
DELETE_YES = "🗑 Yes, delete"
DELETE_NO = "No, keep it"
TO_MENU = "← To settings"
NEW_TITLE = "New profile"
NEW_SECTION_BODY = ("A profile is a section, a niche and filters. Cards come for all "
                    "your profiles at once. What should the new one send?")
NEW_NICHE_BODY = "Which niche?"
PROFILE_EXISTS = "You already have this profile - opening it"
PROFILE_ADDED = "Profile added - pick its areas"
PROFILE_GONE = "This profile is gone"
LAST_PROFILE = "This is your only profile - you can only change it"
DELETED = "Profile deleted"


def profile_name(s: users.Settings) -> str:
    """“📝 Gigs · 💻 Development”: a profile by its section and niche."""
    sections = ", ".join(f"{SECTIONS[k][0]} {SECTIONS[k][1]}" for k in s.sections) or "-"
    niches = ", ".join(f"{n.icon} {niche_label(n.key)}" for n in s.chosen()) or "-"
    return f"{sections} · {niches}"


def profile_button(n: int, s: users.Settings, frozen: bool) -> str:
    """A profile's button on the menu: by its icons alone when its names are
    past a phone's width."""
    label = f"{'⏸' if frozen else n}. {profile_name(s)}"
    if len(label) <= 34:
        return label
    icons = " ".join(SECTIONS[k][0] for k in s.sections) + " · " + \
        " ".join(n.icon for n in s.chosen())
    return f"{'⏸' if frozen else n}. {icons}"


def frozen_line(user: users.User) -> str:
    """Over a profile the plan does not match."""
    n = user.allows.profiles
    return (f"⏸ <b>This profile is not active</b>: the {plan_name(user.plan)} plan has "
            f"{n} {_plural(n, 'profile', 'profiles')}. More - in “{TARIFF}”.")


def profiles_lines(user: users.User) -> list[str]:
    """The menu's list of profiles, a line each, the ones the plan does not
    match marked."""
    return [f"{'⏸' if user.frozen(pid) else i}. {profile_name(s)}"
            for i, (pid, s) in enumerate(user.every_profile, 1)]


def more_profiles(user: users.User) -> str:
    """“➕” past what the plan allows: what it allows, and where more is."""
    n = user.allows.profiles
    more = users.more_profiles(n)
    if not more:
        return f"You can't have more than {n} {_plural(n, 'profile', 'profiles')}"
    where = ", ".join(f"up to {m} on {plan_name(p)}" for m, p in more)
    return (f"The {plan_name(user.plan)} plan has {n} {_plural(n, 'profile', 'profiles')}"
            f". {where[:1].upper()}{where[1:]}.")


def delete_ask(s: users.Settings) -> str:
    return (f"<b>Delete the profile?</b>\n\n{profile_name(s)}\n\n"
            "Its settings will be gone, and its cards will stop coming.")


# --- plans and payments ------------------------------------------------------

TARIFF = "💳 Plan"
TO_PLANS = "← To plans"

# Written out, since %b follows the host's locale.
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _day(at: float) -> str:
    """“25 Nov 2026”, in RECAP_TZ: with the year, since a term may be twelve
    months and “until 25 Nov” would read as this one's."""
    when = datetime.fromtimestamp(at, config.tz())
    return f"{when.day} {_MONTHS[when.month - 1]} {when.year}"


def _place_names(places: Iterable[str]) -> str:
    return ", ".join(PLACES[p][1] for p in places)


def closed_note(closed: Collection[str]) -> str:
    """“👽 Reddit is on the Pro and Team plans.”: the places a plan does not
    get, each with the plans that do; empty when it gets every one."""
    return "\n".join(f"{PLACES[p][0]} {PLACES[p][1]} is on the "
                     f"{' and '.join(map(plan_name, users.opens(p)))} plans."
                     for p in closed)


def _closed_after() -> str:
    """The trial's closed_note, as a line under what the greeting reads."""
    note = closed_note(users.allows(users.TRIAL_PLAN).closed)
    return f"\n{note}" if note else ""


def _feed(plan: str) -> str:
    """How many cards a plan gives, whether with the places that are not
    every plan's, and how soon: “up to 3 cards a day, without Reddit, delayed
    by 2 hours”."""
    a = users.allows(plan)
    cards = "all cards" if a.daily is None else \
        f"up to {a.daily} {_plural(a.daily, 'card', 'cards')} a day"
    if a.closed:
        cards += f"{' except' if a.daily is None else ', without'} {_place_names(a.closed)}"
    elif paid := users.paid_places():
        cards += f", including {_place_names(paid)}"
    hours = a.delay // 3600
    delay = "right away" if not a.delay else \
        f"delayed by {hours} {_plural(hours, 'hour', 'hours')}"
    return f"{cards}, {delay}"


def plan_gives(plan: str) -> str:
    """What a plan gives, in one line: the profiles, how many cards and how
    soon."""
    where = f" - into a Telegram group, with the “{TAKE_BUTTON}” button" \
        if users.allows(plan).group else ""
    return f"{_profiles(plan)}, {_feed(plan)}{where}"


def _profiles(plan: str) -> str:
    """How many profiles a plan has: “1 profile”, “up to 5 profiles”."""
    n = users.allows(plan).profiles
    profiles = f"{n} {_plural(n, 'profile', 'profiles')}"
    return f"up to {profiles}" if n > 1 else profiles


def _after_trial(plan: str) -> str:
    """What comes after the trial of `plan`, said where a user meets it."""
    return (f"After that the feed keeps running on {plan_name(users.DEFAULT_PLAN)}: "
            f"{_feed(users.DEFAULT_PLAN)}"
            + (f". {plan_name(plan)} is {cost(plan)} a month" if (plan, 1) in users.PRICES else ""))


def plan_line(user: users.User) -> str:
    """Where the user stands: the plan and until when - and, while Pro is
    everyone's (users.PROMO_UNTIL), that they are on Pro until then."""
    if user.promoted:
        return (f"💳 <b>{plan_name(users.PROMO_PLAN)}</b> until {PROMO_ENDS}, "
                f"then the {_held(user)}")
    return f"💳 {_held(user)}{_then(user)}"


def _then(user: users.User) -> str:
    if not user.next_plan or user.paid_until is None:
        return ""
    return (f", then <b>{plan_name(user.next_plan)}</b> until "
            f"{_day(user.paid_until + user.next_term)}")


def _held(user: users.User) -> str:
    """The plan the user holds and until when: “<b>Plus</b> plan until 29 Nov 2026”."""
    name = f"<b>{plan_name(user.plan)}</b>"
    if not users.ends(user.plan):
        return f"{name} plan: {plan_gives(user.plan)}"
    if user.paid_until is None:
        return f"{name} plan, with no end date"
    return f"{name} plan until {_day(user.paid_until)}"


def code_line(code: users.PromoCode) -> str:
    return (f"🎁 <b>Promo code {code.code}:</b> {code.percent}% off one purchase of any plan, "
            f"until {_day(code.until)} {_clock(code.until, MSK)}.")


CODE_BUTTON = "🎁 Enter a promo code"
CODE_ASK = "🎁 Type your promo code here - the prices will change to the discounted ones."
CODE_FIELD = "Promo code"
CODE_UNKNOWN = "There is no such promo code. Check the spelling and send it again."


def code_ended(code: str) -> str:
    return f"The promo code {code} no longer works."


def code_spent(code: str) -> str:
    return f"You have already used the promo code {code}: it is for one purchase."


def plans_screen(user: users.User, offers: bool, code: users.PromoCode | None = None) -> str:
    """/tariff, the first of two steps: where the user stands, what each plan
    gives and costs a month, and - when `offers` - that a plan's button below
    leads to its terms."""
    lines = [f"<b>{TARIFF}</b>", plan_line(user), ""]
    if code:
        lines += [code_line(code), ""]
    if users.on_sale():
        lines[2:2] = [SALE_LINE, ""]
    for key in users.plans():
        group = " per group" if users.allows(key).group else ""
        price = f" · {cost(key, 1, code)} a month{group}" if (key, 1) in users.PRICES else ""
        lines.append(f"<b>{plan_name(key)}</b> - {plan_gives(key)}{price}")
    lines += ["", "A profile is a section (gigs or jobs), a niche and filters."]
    if offers:
        lines.append("Pick a plan below - you'll choose the term (a week or longer) and see "
                     "the price next.")
    lines.append(f"For a team's group chat, see “{TEAM_BUTTON}” - it doesn't change your "
                 "own plan.")
    return "\n".join(lines)


def plan_button(plan: str, code: users.PromoCode | None = None) -> str:
    """A plan on /tariff: the button that opens its terms."""
    return f"{plan_name(plan)} - {money(users.price(plan, 1, code))} a month"


def terms_screen(plan: str, code: users.PromoCode | None = None) -> str:
    """The second step: the plan chosen, what it gives, and that the buttons
    below are its terms, each with its sum."""
    gives = plan_gives(plan)
    return "\n".join([
        f"<b>{TARIFF}: {plan_name(plan)}</b>", "",
        f"{gives[:1].upper()}{gives[1:]}.", "",
        *([code_line(code), ""] if code else []),
        f"Pick a term. {term_days()} {pay_ways()} The term is added to the one you "
        "have, and when you move from Plus to Pro I convert the days left by price. "
        "What you buy during the trial starts after it.",
    ])


def pay_ways() -> str:
    """How a plan is paid, as the screens of its terms say it."""
    if config.cfg.stars_per_usd <= 0:
        return "Payment is in crypto."
    if _crypto():
        return "Payment is in Telegram Stars or in crypto."
    return "Payment is in Telegram Stars."


def term_days() -> str:
    """What a term named in months is: counted in days (users.TERMS). Said
    where a term is picked, before it is paid."""
    month, year = users.TERMS[1], users.TERMS[12]
    return (f"A month is {month} {_plural(month, 'day', 'days')}, 12 months are "
            f"{year} {_plural(year, 'day', 'days')}.")


def _term(months: int) -> str:
    return f"{months} {_plural(months, 'month', 'months')}" if months else "1 week"


def buy_button(plan: str, months: int, code: users.PromoCode | None = None) -> str:
    """A term of a plan and its sum - in Stars first while they are sold.
    The plan is not named: the button stands on that plan's own screen."""
    usd, stars = money(users.price(plan, months, code)), _stars(plan, months, code)
    return f"{_term(months)} - " + (f"{stars_sum(stars)} ({usd})" if stars else usd)


def invoice_text(plan: str, months: int, usd: int, payment_id: int, until: float,
                 test: bool = False) -> str:
    head = f"🧾 <b>Invoice #{payment_id}: {plan_name(plan)} for {_term(months)} - {money(usd)}</b>"
    if test:
        return (f"{head}\n\n🧪 Payment is not connected yet - this is a test invoice. The "
                "button below settles it as if the money had come.")
    return (f"{head}\n\nPay in crypto; the invoice is valid until {_clock(until, MSK)}.\n\n"
            f"1. Tap “{pay_button(usd)}” below - the payment page opens.\n"
            "2. Choose a coin and a network there.\n"
            "3. Send exactly the sum the page shows, from an exchange or a wallet. Add the "
            "exchange's withdrawal fee on top: if less arrives, the plan won't turn on by "
            "itself.\n"
            "4. The plan turns on by itself a few minutes after the network confirms the "
            "transfer, and I'll write to you.\n\n"
            "Cards are not accepted. If something went wrong, write to /support and quote "
            "the invoice number.")


def pay_button(usd: int) -> str:
    return f"💳 Pay {money(usd)}"


def stars_invoice_text(plan: str, months: int, usd: int, stars: int, payment_id: int,
                       until: float, crypto: bool) -> str:
    head = (f"🧾 <b>Invoice #{payment_id}: {plan_name(plan)} for {_term(months)} - "
            f"{stars_sum(stars)}</b>")
    return (f"{head}\n\nPay in Telegram Stars; the invoice is valid until "
            f"{_clock(until, MSK)}.\n\n"
            f"1. Tap “{stars_pay_button(stars)}” below - Telegram opens its payment window.\n"
            "2. Not enough Stars - Telegram offers to buy the rest right there.\n"
            "3. The plan turns on as soon as it is paid, and I'll write to you.\n\n"
            + (f"Prefer crypto? Tap “{CRYPTO_PAY}” - {money(usd)}.\n\n" if crypto else "")
            + "If something went wrong, write to /support and quote the invoice number: "
            "Telegram's own support can't help with purchases in bots.")


def stars_pay_button(stars: int) -> str:
    return f"Pay {stars_sum(stars)}"


CRYPTO_PAY = "₿ Pay in crypto"


def stars_title(plan: str, months: int) -> str:
    return f"{plan_name(plan)} · {_term(months)}"[:32]


def stars_about(plan: str, months: int, payment_id: int) -> str:
    days = users.TERMS[months]
    return (f"{plan_name(plan)} plan for {days} {_plural(days, 'day', 'days')}: "
            f"{plan_gives(plan)}. Invoice #{payment_id}.")[:255]


STARS_GONE = "This invoice is closed - open a new one in /tariff."
STARS_NOT_YOURS = "This invoice isn't yours - open your own in /tariff."


def stars_back_notice(payment_id: int, stars: int, twice: bool) -> str:
    if twice:
        return (f"↩️ Invoice #{payment_id} was paid already, so I returned the second "
                f"payment: {stars_sum(stars)} are yours again.")
    return (f"↩️ <b>The payment for invoice #{payment_id} came, but the plan couldn't be "
            f"turned on</b> - I returned {stars_sum(stars)}.\n\nWe know about it. If you "
            f"need the plan, write to /support and quote the invoice number - #{payment_id}.")


TEST_PAY = "✅ Paid (test)"
INVOICE_FAILED = "Couldn't make the invoice - try again in a couple of minutes."
INVOICES_OPEN = ("Several invoices are open already - pay one of them or wait "
                 "until they run out: each lasts an hour.")
INVOICE_GONE = "This invoice is gone."
NO_OFFER = "This plan can't be bought right now."
# The plans opened while Pro is free for everyone (users.PROMO_UNTIL).
# When it ends (users.PROMO_UNTIL), as the lines that say it name it.
PROMO_ENDS = "Nov 26, 16:00 Moscow time"
PROMO = f"🎁 Pro is free for everyone right now - you're already on Pro until {PROMO_ENDS}"


def pay_soon(team: list[str]) -> str:
    return ("Payment is coming soon"
            + (f" - for now, write to {contacts(team)}" if team else "") + ".")


def paid_notice(user: users.User) -> str:
    if user.next_plan:
        head = (f"✅ <b>Payment received!</b>\n\n{plan_line(user)}.\n"
                f"{plan_name(user.next_plan)} starts by itself when the trial ends. "
                f"Need it now? Tap “{start_now_button(user.next_plan)}” below - I'll convert "
                "the trial days left by price.")
    else:
        head = f"✅ <b>Payment received!</b>\n\n{plan_line(user)}: {plan_gives(user.plan)}."
    return head + _plan_next(user)


def given_notice(user: users.User) -> str:
    until = f" until {_day(user.paid_until)}" if user.paid_until else " with no end date"
    return (f"🎁 <b>You've been given {plan_name(user.plan)}</b>{until}: {plan_gives(user.plan)}."
            + _plan_next(user))


def _plan_next(user: users.User) -> str:
    return (("\nAdd profiles - /settings." if user.allows.profiles > 1 else "")
            + (f"\n\n⏸ Your feed is still paused - turn it on with the “{RESUME}” button "
               "below." if user.paused else ""))


def payment_trouble_notice(payment_id: int, usd: int, status: str) -> str:
    why = {"wrong_amount": f"Less than {money(usd)} arrived: most likely the exchange took its "
                           "withdrawal fee out of the sum.\n\n",
           "refund_fail": "The payment service tried to return the payment, and the refund "
                          "failed.\n\n",
           "paid": "", "paid_over": ""}.get(
        status, "The payment service held the payment or returned it.\n\n")
    return (f"⚠️ <b>A payment for invoice #{payment_id} arrived, but the plan didn't turn on "
            f"by itself.</b>\n\n{why}We already know and will sort it out. To make it faster, "
            f"write to /support and quote the invoice number - #{payment_id}.")


def payment_failed_notice(payment_id: int) -> str:
    return (f"⚠️ <b>The payment for invoice #{payment_id} didn't go through</b>: the payment "
            "service reported an error.\n\nIf the money has already left you, write to /support "
            f"and quote the invoice number - #{payment_id}: we'll sort it out. To pay again, "
            "open a new invoice in /tariff.")


def invoice_expired_notice(payment_id: int) -> str:
    return (f"⌛ Invoice #{payment_id} has run out - no payment came for it. You can pay with "
            "a new invoice in /tariff.\n\nIf you have already sent the payment and the network "
            "is still confirming it, there is nothing to do: once it arrives, the plan turns "
            "on by itself and I'll write to you.")


def ending_notice(user: users.User) -> str:
    """The day before a plan ends."""
    free = plan_name(users.DEFAULT_PLAN)
    return (f"⏳ Your <b>{plan_name(user.plan)}</b> plan ends on {_day(user.paid_until or 0)}. "
            f"After that - {free}: {plan_gives(users.DEFAULT_PLAN)}.\n"
            "Renew it with the button below.")


def next_started_notice(user: users.User) -> str:
    nxt = user.next_plan or ""
    return (f"Your trial has ended, <b>{plan_name(nxt)}</b> is on until "
            f"{_day((user.paid_until or 0) + user.next_term)}: {plan_gives(nxt)}.")


def start_now_button(plan: str) -> str:
    return f"⚡ {plan_name(plan)} now"


def started_now(user: users.User) -> str:
    return f"⚡ {plan_name(user.plan)} is on until {_day(user.paid_until or 0)}"


NOTHING_WAITS = "It's on already - here are the plans."


def cost(plan: str, months: int = 1, code: users.PromoCode | None = None) -> str:
    now, was = users.price(plan, months, code), users.PRICES[(plan, months)]
    return money(now) if now == was else f"{money(now)} (was {money(was)})"
SALE_LINE = "🔥 <b>Cyber Week:</b> lower prices until the end of December 6."


def ended_notice(plan: str) -> str:
    free = plan_name(users.DEFAULT_PLAN)
    return (f"Your <b>{plan_name(plan)}</b> plan has ended, now it is {free}: "
            f"{plan_gives(users.DEFAULT_PLAN)}. Get it back with the button below.")


def capped_notice(daily: int) -> str:
    return (f"The {plan_name(users.DEFAULT_PLAN)} plan has {daily} "
            f"{_plural(daily, 'card', 'cards')} a day, and today's are used up: I won't "
            f"send anything else that fits until tomorrow. On {plan_name(UNCAPPED)} - "
            f"{_feed(UNCAPPED)}.")


# --- a group's feed: the Team plan ------------------------------------------

# “Mine” on a group's card.
TAKE_BUTTON = "🙋 Mine"
# One sentence, where the Russian has two with no stop after them.
TAKE_ON = "It's yours and the others see it - tap again to let it go"
TAKE_OFF = "Released - the card is free again"
TAKE_FREE = "The card is already free - updated"
TAKE_MINE = "Already yours - updated"
TAKE_GONE = "it can no longer be taken"
TAKE_DM = "“Mine” works only in a group"


def taken_button(name: str) -> str:
    return f"✋ Taken: {name[:24]}"


def taken_line(name: str) -> str:
    return f"✋ <b>Taken: {html.escape(name)}</b>"


def take_held(name: str) -> str:
    """A tap on a card someone else took: a window, so sentences in full."""
    return f"Already taken by {name[:48]}. Only the one who took it can let it go."


TEAM_BUTTON = "👥 Team for groups"
GROUPS_BUTTON = "👥 My groups"
GROUP_ADD = "➕ Add to a group"
GROUP_RENEW = "💳 Renew Team"
GROUP_OPEN = "👥 Open the group"
TO_GROUPS = "← My groups"
GROUP_SETTINGS = "⚙️ Group feed settings"
NEW_GROUP = "⏳ New group"


def _title(group: users.User) -> str:
    """“Design studio” - a group by its name, escaped; one not added yet has none."""
    return f"“{html.escape(group.name)}”" if group.name else "new group"


def team_screen(has_groups: bool, code: users.PromoCode | None = None) -> str:
    """What the group's plan is, how it is connected, and what it costs."""
    terms = _group_terms()
    plan = terms[0][0] if terms else users.DEFAULT_PLAN
    prices = " · ".join(buy_button(p, m, code) for p, m in terms)
    return "\n".join([
        f"<b>👥 {plan_name(plan)} - a feed into a Telegram group</b>", "",
        f"Cards go to your Telegram group instead of your private chat: {_profiles(plan)}, "
        f"{_feed(plan)}. Each has a “{TAKE_BUTTON}” button: whoever taps first takes it, "
        "and the others see who.",
        "One person pays - the group's owner; the price is per group. Your own plan "
        "stays as it is.", "",
        f"<b>Price:</b> {prices}", *([code_line(code)] if code else []), term_days(), "",
        "1. Pay with a button below.",
        f"2. Tap “{GROUP_ADD}” and pick a group - the link works once.",
        "3. I'll set the group's feed up as your first profile right away. You and the "
        f"group's admins can change it - in “{GROUPS_BUTTON}”.",
        *(["", f"To renew a group you already have - “{GROUPS_BUTTON}”."] if has_groups
          else []),
    ])


# Why a group's feed does not go there, in the order group_state looks:
# (what to check, a word for a list, the line for its screen).
_GROUP_STATES = (
    (lambda g: not g.allows.group, "Team has ended",
     "⏹ <b>Team has ended</b> - no cards go to the group"),
    (lambda g: not g.set_up, "the bot is not in the group yet",
     f"⏳ <b>The bot is not in the group yet</b> - add it with the “{GROUP_ADD}” button"),
    (lambda g: not g.present, "the bot was removed from the group",
     "📵 <b>The bot was removed from the group</b> - no cards go there. Add it again"),
    (lambda g: not g.can_post, "the bot can't write",
     "🔇 <b>The bot can't write in the group</b> - let it send messages "
     "and write /settings in the group"),
)


def group_state(group: users.User, short: bool = False) -> str:
    """Whether the group's feed goes there, and if not, why - in a few
    words for a list when `short`."""
    for off, word, line in _GROUP_STATES:
        if off(group):
            return word if short else line
    return "the feed is on" if short else "🟢 The feed goes to the group"


def group_plan_line(group: users.User) -> str:
    """The group's plan and until when; a group past its Team, that it ended."""
    if not group.allows.group:
        return f"💳 The Team plan has ended - “{GROUP_RENEW}” below"
    return plan_line(group)


def group_head(group: users.User) -> str:
    """A group's name, where its feed stands, and its plan - or, once Team
    ended, which button brings it back."""
    plan = (group_plan_line(group) if group.allows.group
            else f"To get the feed back - “{GROUP_RENEW}” below")
    return f"<b>👥 Group {_title(group)}</b>\n{group_state(group)}\n{plan}"


def group_button(group: users.User) -> str:
    """A group's button in “My groups”: its name, or that it is not added."""
    if not group.set_up:
        return NEW_GROUP
    mark = "🟢" if group.gets_cards else "⏸"
    label = f"{mark} {group.name or 'Group'}"
    return label if len(label) <= 34 else label[:33] + "…"


def groups_screen(groups: list[users.User]) -> str:
    """“My groups”: the groups the user pays for, a line each."""
    lines = [f"<b>{GROUPS_BUTTON}</b>", ""]
    if not groups:
        lines.append("No groups yet. Team is a feed of gigs and jobs into a Telegram group, "
                     f"with the “{TAKE_BUTTON}” button on each card.")
        return "\n".join(lines)
    for g in groups:
        when = f" until {_day(g.paid_until)}" if g.paid_until and g.allows.group else ""
        lines.append(f"• {_title(g)}{when} - {group_state(g, short=True)}")
    lines += ["", "Open a group to change its feed or renew it."]
    return "\n".join(lines)


def group_plans_screen(group: users.User, offered: bool = True,
                       code: users.PromoCode | None = None) -> str:
    """A group's plan and what renewing it costs - or, for a plan given with
    no end (`offered` False), that there is nothing to renew."""
    terms = _group_terms()
    plan = terms[0][0] if terms else users.DEFAULT_PLAN
    head = [f"<b>💳 Team for the group {_title(group)}</b>", group_plan_line(group), ""]
    if not offered:
        return "\n".join([*head, "The plan has no end date - there is nothing to renew."])
    prices = " · ".join(buy_button(p, m, code) for p, m in terms)
    return "\n".join([
        *head, f"{plan_name(plan)}: {plan_gives(plan)}.", f"<b>Price:</b> {prices}",
        *([code_line(code)] if code else []), "",
        f"{term_days()} {pay_ways()} The term is added to the one the group has; "
        "your own plan stays as it is.",
    ])


def team_paid_notice(group: users.User) -> str:
    """A Team payment settled: for a group not added yet, how to add it."""
    head = f"✅ <b>Payment received!</b> Team for the group {_title(group)}"
    if group.set_up:
        return f"{head} until {_day(group.paid_until or 0)}."
    return (f"✅ <b>Payment received!</b> Team until {_day(group.paid_until or 0)}.\n\n"
            f"Now add me to the group with the “{GROUP_ADD}” button - the link works once. "
            "I'll set the group's feed up as your first profile right away; you can change "
            f"it in “{GROUPS_BUTTON}”.")


def team_given_notice(group: users.User) -> str:
    """A Team group given by an admin with /plan: how to add the bot to it."""
    until = f" until {_day(group.paid_until)}" if group.paid_until else " with no end date"
    return (f"🎁 <b>You've been given Team</b>{until}.\n\n"
            f"Add me to the group with the “{GROUP_ADD}” button - the link works once. "
            "I'll set the group's feed up as your first profile right away; you can change "
            f"it in “{GROUPS_BUTTON}”.")


def group_bound_notice(group: users.User) -> str:
    return (f"✅ The group {_title(group)} is connected - cards will go there. I've set its "
            f"feed up as your first profile; to change it - “{GROUP_OPEN}”.")


def group_kept_notice(group: users.User) -> str:
    """A link used in the chat of a group whose Team ended: that group
    renewed, with the feed it had - whoever set it up."""
    return (f"✅ The group {_title(group)} is connected again - cards will go there. I kept "
            f"its feed as it was set up before; to change it - “{GROUP_OPEN}”.")


def team_link_held(group: users.User, chat: str | None, payment_id: int | None) -> str:
    """A Team link used in a chat whose feed runs already: nothing changed
    there, the link still works in another group, and the term paid for
    runs from the payment."""
    where = f"the group “{html.escape(chat)}”" if chat else "a group"
    invoice = f" with the invoice number #{payment_id}" if payment_id else ""
    return (f"⚠️ The Team link was opened in {where}, but a feed already goes there - I left "
            f"it as it was. The link still works: add me to another group with the "
            f"“{GROUP_ADD}” button. The new group's term runs from the payment - until "
            f"{_day(group.paid_until or 0)}. If you don't need a second feed, write to "
            f"support (/support){invoice}.")


def group_removed_notice(group: users.User) -> str:
    return (f"📵 I was removed from the group {_title(group)} - no cards go there. To get "
            "the feed back, add me to the group again; the Team term keeps running "
            "meanwhile.")


def group_muted_notice(group: users.User) -> str:
    return (f"🔇 I'm not allowed to write in the group {_title(group)} - no cards go there. "
            "Let the bot send messages, then write /settings in the group - by the "
            "answer I'll know I can write again.")


def group_back_notice(group: users.User) -> str:
    if not group.allows.group:
        return (f"I can write in the group {_title(group)} again, but Team has ended there "
                f"- no cards go. To get the feed back - “{GROUP_RENEW}”.")
    return f"🟢 I can write in the group {_title(group)} again - cards go there once more."


def group_ending_notice(group: users.User) -> str:
    return (f"⏳ Team for the group {_title(group)} ends on {_day(group.paid_until or 0)}: "
            "after that, cards will stop coming to the group. Renew it with the button below.")


def group_ended_notice(group: users.User) -> str:
    return (f"Team for the group {_title(group)} has ended - no more cards go there. "
            "Get it back with the button below.")


GROUP_ENDED = ("⏹ The Team plan has ended - there will be no more cards here. The owner can "
               "renew it: in a private chat with the bot, /settings → "
               f"“{GROUPS_BUTTON}” → “{GROUP_RENEW}”.")
# What the bot says in a group.
GROUP_HOW = ("👋 Hi! A feed of gigs and jobs for a group is connected in a private chat "
             f"with me: /tariff → “{TEAM_BUTTON}”. After the payment you get a link that "
             "adds me to the group.")
GROUP_BOUND = ("✅ <b>The feed is connected</b>: gigs and jobs will come here. "
               f"“{TAKE_BUTTON}” on a card takes it: whoever taps first takes it, "
               "and the others see who. The owner and the group's admins set the feed up - "
               "/settings.")
GROUP_TOKEN_USED = ("This link has been used already or is wrong. The owner gets a new one: "
                    f"/tariff → “{TEAM_BUTTON}” in a private chat with me.")
GROUP_ALREADY = "The feed is already connected to this group. Who sets it up - /settings."
GROUP_GONE = ("You no longer have this group: its feed is set up by the owner and the "
              "group's admins")
GROUP_NOT_ADDED = f"Add the bot to the group first - the “{GROUP_ADD}” button"
GROUP_PAY_OWNER = "The group is paid for by its owner"
# One sentence, as TAKE_ON.
GROUP_CHECK_FAILED = "Couldn't ask Telegram whether you are an admin of the group - try again"
HERE_NO_TOPICS = "This group has no topics - the feed goes to the main chat."
HERE_NOT_YOURS = "The group's owner or an admin picks the feed's topic."


def _topic(group: users.User) -> str:
    """The topic a group's feed goes to, as the screens name it."""
    if not group.thread:
        return "General"
    return f"“{group.thread_name}”" if group.thread_name else "the one picked with /here"


def topic_button(group: users.User) -> str:
    return f"🧵 Topic: {_topic(group)}"


def topic_screen(group: users.User) -> str:
    return ("🧵 <b>Topic for the feed</b>\n\n"
            f"Cards go here now: {html.escape(_topic(group))}.\n\n"
            "To change it, send /here in the topic you want - the feed goes there. /here in "
            "General moves it back. The group's owner or an admin can do it.")


def here_set(thread: bool) -> str:
    """/here done: the feed goes to this topic, or to General."""
    return ("✅ The group's feed goes here, to this topic, now." if thread
            else "✅ The group's feed goes to General now.")


def group_who(group: users.User, owner: users.User | None) -> str:
    """/settings in a group: who sets its feed up, and where."""
    name = html.escape(owner.name) if owner and owner.name else "the owner"
    return (f"This group's feed is set up by {name} (the owner) and the group's admins - in "
            f"a private chat with me, with the button below. {group_state(group)}.")


# --- answers to the commands -------------------------------------------------

# “paused” is said of a pause alone and “stopped” of a stop alone, and a stop
# is “not sending you anything” in each of its four answers.
PAUSED = ("⏸ <b>The feed is paused</b>: no cards are coming, your settings are kept. What "
          "I find during the pause won't come later.\n"
          "You'll still get the occasional announcement; to get nothing at all, send /stop.\n"
          "To turn it on - /resume.")
ALREADY_PAUSED = "The feed is already paused. To turn it on - /resume."
PAUSE_WHEN_STOPPED = ("⏹ The feed is already stopped - nothing is coming. "
                      "To turn it on - /resume.")
RESUMED = ("▶️ <b>The feed is back on</b> - I'm sending new gigs and jobs that fit your "
           "settings.")
ALREADY_ON = "The feed is already on. To change the settings - /settings."
STOPPED = ("⏹ OK, I won't send you anything else - no cards, no announcements. "
           "Your settings are saved; to come back, send /resume.")
ALREADY_STOPPED = "I've already stopped sending you anything. To come back, send /resume."
# The same two for someone with no feed to come back to.
STOPPED_NEW = ("⏹ OK, I won't send you anything else. To come back and set up the "
               "feed, send /start.")
ALREADY_STOPPED_NEW = ("I've already stopped sending you anything. To set up the feed, "
                       "send /start.")


def plan_runs(user: users.User) -> str:
    """After /pause's or /stop's answer, for a plan with an end date: its days
    run on. Nothing for a plan with no end."""
    if not users.ends(user.plan) or user.paid_until is None:
        return ""
    return (f"\n💳 Your <b>{plan_name(user.plan)}</b> plan keeps running until "
            f"{_day(user.paid_until)}: its days don't freeze while the feed is off.")


NOT_SET_UP = ("The feed is not set up yet - it takes a minute: tap the button below or "
              "send /start.")
WELCOME_BACK = "👋 <b>Welcome back! The feed is on again.</b>"
WELCOME_BACK_PAUSED = ("👋 <b>Welcome back! The feed is still paused</b>: it was paused "
                       f"before /stop. To turn it on - the “{RESUME}” button below.")
DM_ONLY = "This works in a private chat - write /start to me there. /help - what I can do."
OLD_TEXT_LINK = ("This link no longer works: I don't send the post's text separately any "
                 f"more. Open the post with the “{POST_BUTTON}” button on the card.")
BANNED = "Your access to this bot has been blocked."
TOO_FAST = "Too many messages and taps in a row. Give me half a minute, and I'll answer again."


def banned_notice(team: list[str]) -> str:
    """What a banned user is told in the DM, whatever they write: the
    refusal, and whom to write to if it is a mistake."""
    return BANNED + (f" If this is a mistake, write to {contacts(team)}." if team else "")


_UNKNOWN_TEXT = "I only understand buttons and the commands from the menu."
_UNKNOWN_COMMAND = "I don't have that command."
_UNKNOWN_WHERE = ("/settings - settings, /me - stats, /help - what I can do, "
                  "/support - write to a person.")
_UNKNOWN_OFF = {
    PAUSED_STATE: f"{STATUS_PAUSED}. Turn it on with the button below or with /resume.",
    STOPPED_STATE: f"{STATUS_STOPPED}. Turn it on with the button below or with /resume.",
}
_UNKNOWN_ON = f"{STATUS_ON} - I'll send anything new as soon as I find it."


def unknown(state: str = ON, command: bool = False) -> str:
    """The feed's state first, whatever it is; then that nobody reads this."""
    lead = _UNKNOWN_COMMAND if command else _UNKNOWN_TEXT
    return f"{_UNKNOWN_OFF.get(state, _UNKNOWN_ON)}\n\n{lead}\n{_UNKNOWN_WHERE}"


def invitation() -> str:
    """The one message a subscriber of the old feed gets: the feed they had
    is off, and setting up the new one is a minute."""
    return (
        "👋 <b>I've been updated!</b>\n\n"
        "The old shared feed is off - now everyone has their own: only gigs "
        f"and jobs for your niches ({_niche_list()}), with filters by budget, "
        "salary, work format and country.\n\n"
        "Until you set it up, nothing will come. "
        f"Setup takes a minute, and the first {users.TRIAL_DAYS} days are a free "
        f"{plan_name(users.TRIAL_PLAN)} trial."
    )


# --- the card ----------------------------------------------------------------

# A card's title when stage 2 wrote none, by section.
UNTITLED = {"order": "Gig", "vacancy": "Job"}

# Under the title, before the niche: which section the post is in.
CARD_SECTIONS = {"order": "📝 Gig", "vacancy": "💼 Job"}
NO_BUDGET = "💰 Budget not stated"


def per_month(usd: int) -> str:
    """Beside a rate on a card, the month of it the filters compared:
    “≈ $3 200/mo”."""
    return f"≈ {money(usd)}/mo"


# A vacancy's format.
WORK_FORMATS = {"remote": "🏠 remote", "office": "🏢 office", "hybrid": "🔀 hybrid"}
# The bot's clock as a card names it when it is Moscow's.
MSK = "MSK"
# The platforms a card names in words of its own; the rest are proper names.
CARD_PLATFORMS = {"boards": "Job boards", "mail": "Mail"}
# Over the post's own words, folded at the bottom of the card.
ORIGINAL = "📄 <i>Post text:</i>"


def reposts(more: int, links_html: list[str]) -> str:
    """The post's `more` other copies, a link each: “🔁 In 3 more places:
    @chat · r/forhire · HN”; and past the links shown, how many are not."""
    rest = more - len(links_html)
    return (f"🔁 In {more} more {_plural(more, 'place', 'places')}: "
            + " · ".join(links_html) + (f" +{rest}" if rest > 0 else ""))


BOT_CHANCE = "🤖 Chance the author is a bot: {n}%"
BOT_SIGNS = {
    "program": "a Telegram bot account",
    "nameless": "no @name",
    "hidden": "invisible characters in the text",
    "copies": "other accounts post the same text",
    "busy": "posts too often",
    "new": "new account",
    "repeats": "repeats one text",
}
# A copy in a chat with no public name, as its link is named.
# "Closed", since a "private chat" is the reader's own with the bot.
PRIVATE_CHAT = "closed chat"
PRIVATE_POST = "🔒 <i>A closed chat: the post opens only if you are a member</i>"
TITLE_ONLY = "📭 <i>Only the title came through - open the post for the full description</i>"
PITCH_BUTTON = "📨 Applied"
PITCHED_BUTTON = "✅ Applied"

PITCH_ON = "Marked: application sent. Only you see it. Tap again to unmark."
PITCH_OFF = "Mark removed"
PITCH_ALREADY_ON = "Already marked - the card is updated"
PITCH_ALREADY_OFF = "The mark is already gone - the card is updated"

PITCH_GONE = "the mark can no longer be changed"


def order_gone(days: int, cannot: str | None = None) -> str:
    """A tap on a card older than orders are kept: what it can no longer do."""
    return (f"This card is older than {days} {_plural(days, 'day', 'days')}"
            f" - {cannot or PITCH_GONE}.")


# What “Block” on a card that old can no longer do, and what still can.
BAN_GONE = "its author can no longer be blocked from it, only with /block"


# --- after setup -------------------------------------------------------------

def sample_head(n: int, total: int) -> str:
    """The one message above the cards a user who has just set up is sent:
    `n` of them, of the `total` the last day had for their settings - and
    what the two buttons under each are for, said once, here."""
    cards = f"{n} {_plural(n, 'card', 'cards')}"
    if total > n:
        found = (f"👇 Here {_plural(n, 'is the freshest card', f'are the {n} freshest cards')} "
                 f"for your settings - there were {total} in {_LAST_DAY}.")
    else:
        found = f"👇 Here is what I found for your settings in {_LAST_DAY}: {cards}."
    return (f"{found}\n\n“{POST_BUTTON}” leads to the gig or job, and “{PITCH_BUTTON}” is "
            "a mark for yourself that you have applied.")


def sample_none(hidden: int) -> str:
    """The same message when the last day had nothing: that it is not a
    fault, and - when the user's own filters hid something (`hidden`) - that
    loosening them is the way to more."""
    lead = f"🔎 I found nothing for your settings in {_LAST_DAY}."
    if hidden:
        return (f"{lead} Your filters hid {hidden} {_plural(hidden, 'card', 'cards')} "
                "- you can loosen them in /settings. I'll send anything new "
                "as soon as I find it.")
    return (f"{lead} That's normal: gigs and jobs come in waves, and I'll send anything new "
            "as soon as I find it. If it stays quiet, loosen the filters or pick other areas "
            "in /settings.")


# --- /me ---------------------------------------------------------------------

# Where a card came from, as a user's own numbers name it: place key ->
# (icon, name), in the order /me lists them.
PLACES = {
    "telegram": ("💬", "Telegram"),
    "reddit": ("👽", "Reddit"),
    "hn": ("🟧", "Hacker News"),
    "boards": ("📋", "Job boards"),
    LINKEDIN: ("🟦", "LinkedIn"),
    "mail": ("📬", "Forums"),
}

ME_HEAD = "📊 <b>Your stats</b>"
# The feed's state, when it is off: the screen's first line under the head.
ME_OFF = {
    PAUSED_STATE: f"{STATUS_PAUSED}. Turn it on with the button below or with /resume.",
    STOPPED_STATE: f"{STATUS_STOPPED}. Turn it on with the button below or with /resume.",
}
ME_EMPTY = ("No cards yet: I'll send one as soon as I find a gig or a job "
            "for your settings. To change them - /settings.")
# The same with the feed off: no promise of what is not coming.
ME_EMPTY_OFF = "No cards yet."
ME_NO_MARKS = (f"Tap “{PITCH_BUTTON}” under a card when you apply - "
               "and your applications will be counted here.")
ME_OVERLAP = "<i>A card can be in two niches at once, so they add up to more.</i>"
KEPT_ASK = f"To loosen the filters - the “{SETTINGS}” button below."


def me_html(spans: list[tuple[int, dict[str, int]]], kept: dict[str, int] | None = None,
            settings: users.Settings | None = None, state: str = ON) -> str:
    """/me: the cards that came and the user's own applications, a line a
    range; the last week by section, niche and place; then what the user's
    filters kept from them. `state` is the feed's: said first when it is off.
    HTML."""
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
    wider range that says no more than the one before it is left out."""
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
    return f"Last {days} {_plural(days, 'day', 'days')}"


def _marked(cards: int, pitched: int) -> str:
    """“ · 📨 Applications: 5 (21%)”: the presses of “Applied” - nothing when
    there were none - and their share of the cards when there are enough
    cards for one."""
    if not pitched:
        return ""
    share = (f" ({round(100 * pitched / cards)}%)"
             if pitched <= cards and cards >= ME_SHARE_FROM else "")
    return f" · 📨 Applications: {pitched}{share}"


def _breakdown(days: int, numbers: dict[str, int]) -> list[str]:
    """One range's cards by section - each with its own marks - by niche and
    by where they came from. Only a range of ME_DAYS comes here, so the head
    reads “in the last 7 days”."""
    lines = [f"<b>What came in the {_span_title(days).lower()}</b>"]
    sections = [f"{icon} {name} {numbers[f'cards:{key}']}"
                + (f" (📨 {marks})" if (marks := numbers.get(f"pitched:{key}")) else "")
                for key, (icon, name, _) in SECTIONS.items() if numbers.get(f"cards:{key}")]
    if sections:
        lines.append(" · ".join(sections))
    found = [(f"{n.icon} {niche_label(n.key)}", numbers[f"cards:niche:{n.key}"])
             for n in catalog.CATALOG if numbers.get(f"cards:niche:{n.key}")]
    if found:
        lines.append("Niches: " + " · ".join(f"{name} {count}" for name, count in found))
        if sum(count for _, count in found) > numbers.get("cards", 0):
            lines.append(ME_OVERLAP)
    places = [f"{icon} {name} {numbers[f'cards:src:{key}']}"
              for key, (icon, name) in PLACES.items() if numbers.get(f"cards:src:{key}")]
    if places:
        lines.append("Sources: " + " · ".join(places))
    return lines


def beyond_line(kept: dict[str, int]) -> str:
    """How many posts of the last KEPT_DAYS fit everything the user set and
    came only from a place their plan does not get (match.PLAN), and which
    plans do; empty when there were none."""
    if not (n := kept.get(PLAN, 0)):
        return ""
    paid = users.paid_places()
    return (f"In the last {KEPT_DAYS} {_plural(KEPT_DAYS, 'day', 'days')} {n} more "
            f"{_plural(n, 'card that fits', 'cards that fit')} your settings "
            f"{_plural(n, 'was', 'were')} only on {_place_names(paid)}.\n"
            f"{closed_note(paid)} To change your plan - /tariff.")


def kept_lines(kept: dict[str, int], s: users.Settings | None) -> list[str]:
    """What the user's own filters kept from them (`kept`: {reason: posts},
    match.FILTERS), a line a filter under how many in all - nothing when
    they kept nothing. Each line opens with the icon of the part of
    /settings that changes it and names what is set there - unless `s` is
    None, for a user matched on several profiles."""
    named = s is not None
    s = s or users.Settings()
    out_formats = ", ".join(format_name(f)[1] for f in facts.WORK_FORMATS
                            if f in s.exclude_formats)
    out_markets = ", ".join(MARKET_NAMES[m.country] for m in users.MARKETS if s.leaves_out(m))
    out_places = ", ".join(name for key, (_, name) in PLACES.items() if key in s.exclude_places)
    rows = [
        (kept.get("place", 0), "📡 source" + (f": {out_places}" if out_places else "")),
        (kept.get("budget", 0),
         f"💰 budget below {money(s.min_budget_usd) if named else 'the minimum'}"),
        (kept.get("no_budget", 0), "💰 budget not stated"),
        (kept.get("salary", 0),
         f"💵 salary below {money(s.min_salary_usd) + ' a month' if named else 'the minimum'}"),
        (kept.get("no_salary", 0), "💵 salary not stated"),
        (kept.get("format", 0), "🏠 work format" + (f": {out_formats}" if out_formats else "")),
        (kept.get("country", 0) + kept.get("currency", 0),
         "🌍 country or its currency" + (f": {out_markets}" if out_markets else "")),
        (kept.get("only_from", 0), "🛂 only for other regions"
         + (f" (yours: {REGION_NAMES[home.key]})" if (home := users.region(s.home_region))
            else "")),
    ]
    total = sum(n for n, _ in rows)
    if not total:
        return []
    week = f"{KEPT_DAYS} {_plural(KEPT_DAYS, 'day', 'days')}"
    return [f"🔎 <b>In the last {week} your filters hid {total} "
            f"{_plural(total, 'card', 'cards')}:</b>",
            *(f"{label} - {n}" for n, label in rows if n)]


# --- the command menu and /help ----------------------------------------------

# What a user sees in Telegram's menu, and in /help, in this order: each within
# texts.COMMAND_CHARS, lower case first, no full stop.
COMMANDS = (
    ("start", "set up the feed"),
    ("settings", "settings: sections, niches, filters"),
    ("me", "stats: cards and applications"),
    ("tariff", "plan and payment"),
    ("pause", "pause: no cards come"),
    ("resume", "turn the feed back on"),
    ("stop", "send nothing, not even the bot's news"),
    ("support", "support: write to a person"),
    ("paysupport", "a question about a payment"),
    ("help", "what I can do"),
)
ADMIN_ONLY = "This command is for admins only. /help - what everyone can use."
# The commands a group sees in its menu.
GROUP_COMMANDS = (("settings", "who sets up the group's feed"),
                  ("here", "send the group's feed to this topic"), ("help", "what I can do"))


# --- support -------------------------------------------------------------------

SUPPORT = "🛟 Support"


def contacts(handles: list[str]) -> str:
    """The team's accounts in a sentence: “@a or @b”."""
    named = [f"@{h}" for h in handles]
    return " or ".join([", ".join(named[:-1]), named[-1]] if len(named) > 2 else named)


def support_button(handle: str) -> str:
    return f"Write to @{handle}"


def support_screen(handles: list[str]) -> str:
    """/support and “🛟 Support” in the settings: who answers - people, by
    name - what to write about, and how to tell them from someone posing as
    them. The buttons under it open each one's chat."""
    team = "\n".join(f"@{html.escape(h)}" for h in handles)
    return (
        "<b>Support</b>\n\n"
        "The bot's team:\n"
        f"{team}\n\n"
        "<b>Write if</b>\n"
        "• something doesn't work or no cards come\n"
        "• something is wrong with a payment - quote the invoice number\n"
        "• what comes is not what you need\n"
        "• you need a niche or a platform that is not here\n"
        "• you have a question or an idea\n\n"
        "Describe what happened and attach a screenshot - we'll sort it out faster.\n\n"
        "<b>These are our only accounts.</b> You only ever pay with the button in /tariff "
        "- the bot makes the invoice itself. We never ask you to send money in a private "
        "message, and never ask for passwords, Telegram codes or access to your account. "
        "If someone writes in our name and asks for any of that, it's a scammer - don't "
        "answer."
    )


def support(handles: list[str]) -> str:
    """The line of /help that says whom to write to."""
    return (f"<p>Got a question or need a niche that is not here? Write to "
            f"{html.escape(contacts(handles))} - a person answers. More - /support.</p>")


def help_html(commands: list[str], team: list[str]) -> str:
    """/help for everyone, rich HTML: what the bot does, the two sections, the
    buttons on a card, the commands (`commands`, written out by the caller),
    and whom to write to (`team`, telegram.support_team)."""
    return (
        "<h3>🤖 What I can do</h3>"
        f"<p>I send fresh gigs and jobs for freelancers: {_niche_list()}. "
        f"I read {READS} and filter out ads, CVs, spam and unpaid work.</p>"
        "<h4>Two sections</h4>"
        + _ul([f"<b>{icon} {name}</b> - {about}" for icon, name, about in SECTIONS.values()])
        + "<p>What to send is your choice - in /settings, by profiles: a profile is a "
        "section, a niche and filters (minimum budget and salary, work format, "
        "countries).</p>"
        "<h4>Buttons under a card</h4>"
        + _ul([
            f"<b>{POST_BUTTON}</b> - the gig or job where it was posted",
            (f"<b>{PITCH_BUTTON}</b> - a mark for yourself that you have applied: "
             "only you see it, and a second tap removes it"),
            (f"<b>{TAKE_BUTTON}</b> - in a group on the Team plan: take the card; whoever "
             "taps first takes it, the others see who, and only the taker can let it go"),
        ])
        + "<h4>Commands</h4>" + _ul(commands)
        + "<p>A pause holds only the cards: what I find meanwhile won't come later. "
        "/stop is for everything: the bot's news won't come either, until you are "
        "back.</p>"
        + support(team)
        + "<h4>Plans</h4>"
        + _ul([f"<b>{plan_name(p)}</b> - {plan_gives(p)}"
               + (f", {cost(p)} a month"
                  + (" per group" if users.allows(p).group else "")
                  if (p, 1) in users.PRICES else "")
               for p in users.PLANS])
        + f"<p>The first {users.TRIAL_DAYS} days are a free {plan_name(users.TRIAL_PLAN)} "
        f"trial, then {plan_name(users.DEFAULT_PLAN)}. To change the plan - /tariff.</p>"
    )


# --- the language --------------------------------------------------------------

# Said once the language is switched to this one.
LANG_SET = "Now in English"
