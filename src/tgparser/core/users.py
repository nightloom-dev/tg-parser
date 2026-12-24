"""What a user of the feed is and what they want sent: the record kept for
everyone who pressed /start, their profiles, and what a plan allows and costs.

Platform-neutral, like the catalog of niches. The store keeps these
(`store.py`, the `users` table), the bot draws the screens that change them
(`delivery/account.py`), and the matching holds them against what was read out
of each post (`facts.py`), with no model asked. Every key and code a setting
holds is the payload's own, so the two compare directly.

A user has one or more **profiles**, each a `Settings`: a section, a niche of
it and the filters, matched on its own — a post goes to the user when any
profile they have on their plan asks for it. The screens give a profile one
section and one niche (`set_section`, `set_niche`); the matching takes any
number, so a profile kept from before profiles, or one written by hand, still
matches what it says. A profile's fields:

  sections            [section, ...] — facts.SECTIONS: "order", "vacancy";
                      compared with the payload's `section`
  niches              {niche key: ALL | [sub-niche key, ...]}, catalog keys
                      (niches.py), compared with the payload's `niches`. ALL
                      ("*") is the whole niche, sub-niches the catalog gains
                      later included; a list is those sub-niches only, and is
                      never empty
  min_budget_usd      int, one of BUDGETS; 0 takes any budget. Compared with
                      the payload's `budget_usd`, orders only
  show_no_budget      bool — an order whose `budget_usd` is None is wanted
  min_salary_usd      int, one of SALARIES; 0 takes any salary. Compared with
                      the payload's `budget_usd`, vacancies only: a salary
                      is stored as a month of it (facts.PER_MONTH)
  show_no_salary      bool — a vacancy whose `budget_usd` is None is wanted
  exclude_formats     [work format, ...] — facts.WORK_FORMATS: "remote",
                      "office", "hybrid" — compared with the payload's
                      `work_format`, vacancies only; never all of them
                      ([] is every format)
  exclude_countries   [ISO 3166-1 alpha-2, ...], compared with `country`
  exclude_currencies  [ISO 4217, ...], compared with `currency`
  home_region         one of facts.REGIONS or None — where the user lives:
                      a post whose `only_from` names regions and not this one
                      is not theirs. None, the default, is nobody asked, and
                      no post is kept back by it — save one that takes only
                      a one-country region (us, ca) whose country the user
                      left out (ONE_COUNTRY)
  exclude_places      [place, ...] — where a post came from, as the bot names
                      it (telegram._place: "telegram", "reddit", "hn",
                      "boards", "linkedin", "mail"); compared with the place
                      the caller gives the matching, since nothing here
                      names a platform. Never every place the bot reads:
                      its screen refuses the last one

The choices the screens offer — the budgets, the salaries, the countries and
currencies to leave out — are here too, each list in one place: a new threshold or a new
country is a line here and nothing else.

What a plan allows is decided by `allows` and nowhere else, and what it costs
by `PRICES`: `free` — one profile, three cards a day, each two hours late;
`plus` — two profiles, every card as it comes; `pro` — five profiles; `team` —
seven, for a Telegram group rather than a person (`Allows.group`). Reddit's
posts go to `pro` and `team` alone (`Allows.closed`). A new
user gets `plus` for TRIAL_DAYS when they finish the setup; a paid plan runs
until `paid_until`, and is `free` again after it (delivery/billing.py) — or
the plan bought on the trial that waited for it (`waits`).

**A reader is a person or a group.** A group the Team plan is paid for is kept
in a `User` too (`User.group`, its id in `groups`): `id` is its chat's id —
negative, as Telegram's group ids are — `name` its title, `owner` who pays,
and its profiles are keyed by that chat id as a person's are by theirs. The
matching takes either alike and never asks which it is.
"""

import json
import logging
import re
import time
from dataclasses import asdict, dataclass, field, replace

from . import facts
from . import niches as catalog

log = logging.getLogger(__name__)

# A niche taken whole: every sub-niche it has, and every one it gains later.
ALL = "*"

# The lowest budgets of an order a user can ask for, in US dollars; 0 is any.
BUDGETS: tuple[int, ...] = (0, 50, 100, 300, 1000)
# The lowest salaries of a vacancy a user can ask for, in US dollars a month;
# 0 is any. A step apart at the low end, where a part-time or a junior's pay
# is told from a full one, and wider above it.
SALARIES: tuple[int, ...] = (0, 500, 1000, 2000, 3000, 5000)


@dataclass(frozen=True)
class Market:
    """A client's country and its currency, left out together: "no clients
    from Russia, no pay in rubles" is one choice. Stored as the two codes,
    since a post may name either without the other. A country whose currency
    is paid the world over has none here: leaving out the United States must
    not leave out every order paid in dollars."""

    country: str          # ISO 3166-1 alpha-2
    currency: str | None  # ISO 4217, or None for the country alone
    # What the bot shows, in Russian; `sign` is None with the currency.
    label: str
    flag: str
    sign: str | None


# What the screens offer to leave out. Nothing is left out by default.
MARKETS: tuple[Market, ...] = (
    Market("RU", "RUB", "Россия", "🇷🇺", "₽"),
    Market("BY", "BYN", "Беларусь", "🇧🇾", "Br"),
    Market("UA", "UAH", "Украина", "🇺🇦", "₴"),
    Market("KZ", "KZT", "Казахстан", "🇰🇿", "₸"),
    Market("UZ", "UZS", "Узбекистан", "🇺🇿", "UZS"),
    Market("IN", "INR", "Индия", "🇮🇳", "₹"),
    Market("PK", "PKR", "Пакистан", "🇵🇰", "Rs"),
    Market("BD", "BDT", "Бангладеш", "🇧🇩", "৳"),
    Market("NG", "NGN", "Нигерия", "🇳🇬", "₦"),
    Market("PH", "PHP", "Филиппины", "🇵🇭", "₱"),
    Market("ID", "IDR", "Индонезия", "🇮🇩", "Rp"),
    Market("VN", "VND", "Вьетнам", "🇻🇳", "₫"),
    Market("EG", "EGP", "Египет", "🇪🇬", "E£"),
    Market("TR", "TRY", "Турция", "🇹🇷", "₺"),
    Market("BR", "BRL", "Бразилия", "🇧🇷", "R$"),
    Market("US", None, "США", "🇺🇸", None),
    Market("CA", "CAD", "Канада", "🇨🇦", "C$"),
    Market("GB", "GBP", "Великобритания", "🇬🇧", "£"),
    Market("AU", "AUD", "Австралия", "🇦🇺", "A$"),
)
_MARKET = {m.country: m for m in MARKETS}


def market(country: str) -> Market | None:
    return _MARKET.get(country)


@dataclass(frozen=True)
class Region:
    """A region a user says they live in (Settings.home_region), keyed as
    facts.REGIONS, as the bot shows it in Russian."""

    key: str
    label: str
    icon: str


REGIONS: tuple[Region, ...] = (
    Region("us", "США", "🇺🇸"),
    Region("ca", "Канада", "🇨🇦"),
    Region("eu", "Европа", "🇪🇺"),
    Region("cis", "СНГ", "🌐"),
    Region("asia", "Азия", "🌏"),
    Region("mena", "Ближний Восток", "🏜"),
    Region("latam", "Латинская Америка", "🌎"),
    Region("africa", "Африка", "🌍"),
    Region("oceania", "Австралия и Океания", "🏝"),
)
_REGION = {r.key: r for r in REGIONS}
# Regions that are one country. A post that takes only theirs is kept from a
# user who left that country out, whether or not they said where they live:
# leaving out the USA means "US only" too.
ONE_COUNTRY = {"us": "US", "ca": "CA"}


def region(key: str | None) -> Region | None:
    return _REGION.get(key) if key else None


# --- settings ----------------------------------------------------------------

@dataclass
class Settings:
    """What one user wants sent. See the module docstring for each field."""

    sections: list[str] = field(default_factory=list)
    niches: dict[str, str | list[str]] = field(default_factory=dict)
    min_budget_usd: int = 0
    show_no_budget: bool = True
    min_salary_usd: int = 0
    show_no_salary: bool = True
    exclude_formats: list[str] = field(default_factory=list)
    exclude_countries: list[str] = field(default_factory=list)
    exclude_currencies: list[str] = field(default_factory=list)
    exclude_places: list[str] = field(default_factory=list)
    home_region: str | None = None

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, sort_keys=True)

    @classmethod
    def from_json(cls, text: str | None) -> "Settings":
        """Whatever the column holds, read as far as it makes sense: a key
        the catalog no longer has stays (the screens skip it, and a niche that
        comes back finds it), a value of the wrong shape is the default."""
        try:
            raw = json.loads(text or "{}")
        except ValueError:
            log.warning("unreadable settings, starting from the defaults: %.80r", text)
            raw = {}
        raw = raw if isinstance(raw, dict) else {}
        out = cls()
        out.sections = [s for s in facts.SECTIONS if s in _strings(raw.get("sections"))]
        niches = raw.get("niches") if isinstance(raw.get("niches"), dict) else {}
        for niche, subs in niches.items():
            if subs == ALL:
                out.niches[str(niche)] = ALL
            elif subs := _strings(subs):
                out.niches[str(niche)] = subs
        budget = raw.get("min_budget_usd")
        out.min_budget_usd = budget if isinstance(budget, int) and budget >= 0 else 0
        out.show_no_budget = raw.get("show_no_budget") is not False
        salary = raw.get("min_salary_usd")
        out.min_salary_usd = salary if isinstance(salary, int) and salary >= 0 else 0
        out.show_no_salary = raw.get("show_no_salary") is not False
        # Never every format: that would be the vacancies turned off, which
        # is the sections' to say.
        formats = [f for f in facts.WORK_FORMATS if f in _strings(raw.get("exclude_formats"))]
        out.exclude_formats = formats if len(formats) < len(facts.WORK_FORMATS) else []
        out.exclude_countries = _strings(raw.get("exclude_countries"))
        out.exclude_currencies = _strings(raw.get("exclude_currencies"))
        out.exclude_places = _strings(raw.get("exclude_places"))
        home = raw.get("home_region")
        out.home_region = home if isinstance(home, str) and home in facts.REGIONS else None
        return out

    def missing(self) -> str | None:
        """What setup cannot finish without: "sections", then "niches"; None
        when nothing is. A niche the catalog no longer has does not count."""
        if not self.sections:
            return "sections"
        if not any(n in catalog.NICHES for n in self.niches):
            return "niches"
        return None

    def chosen(self) -> list[catalog.Niche]:
        """The user's niches the catalog still has, in catalog order."""
        return [n for n in catalog.CATALOG if n.key in self.niches]

    def subs(self, niche: str) -> str | list[str] | None:
        """ALL, the sub-niches chosen in catalog order, or None when the niche
        is not chosen at all."""
        subs = self.niches.get(niche)
        if subs is None or subs == ALL:
            return subs
        found = catalog.NICHES.get(niche)
        order = [s.key for s in found.subs] if found else []
        return sorted(subs, key=lambda s: order.index(s) if s in order else len(order))

    def leaves_out(self, m: Market) -> bool:
        return m.country in self.exclude_countries or (
            m.currency is not None and m.currency in self.exclude_currencies)


def _strings(value: object) -> list[str]:
    if not isinstance(value, list | tuple):
        return []
    return list(dict.fromkeys(str(v) for v in value if isinstance(v, str) and v))


# The changes a screen makes, one per button. Each sets what the button
# offers — a section on, a sub-niche off — rather than flipping it, so a tap
# on a screen drawn before the last change does what it says and no more.

def set_section(s: Settings, section: str, on: bool) -> None:
    """A profile is of one section: turning one on turns the other off."""
    if on:
        s.sections = [section]
    else:
        s.sections = [k for k in s.sections if k != section]


def set_niche(s: Settings, niche: str, on: bool) -> None:
    """A profile is of one niche: turning one on puts it in place of the
    others. A niche turned on is taken whole — the fastest setup is the one
    where the next screen already says «все», and narrowing it is a tap per
    sub-niche; one already on keeps its sub-niches."""
    if on:
        s.niches = {niche: s.niches.get(niche, ALL)}
    else:
        s.niches.pop(niche, None)


def set_sub(s: Settings, niche: str, sub: str, on: bool) -> None:
    """`sub` ALL takes the niche whole. A sub-niche turned on while the niche
    was whole narrows it to that one; the last one turned off makes it whole
    again, since "none of this niche" is turning the niche off, a screen
    before."""
    current = s.niches.get(niche)
    if sub == ALL:
        s.niches[niche] = ALL
        return
    chosen = set() if current in (None, ALL) else set(current)
    chosen = chosen | {sub} if on else chosen - {sub}
    found = catalog.NICHES.get(niche)
    order = [x.key for x in found.subs] if found else sorted(chosen)
    s.niches[niche] = [k for k in order if k in chosen] or ALL


def set_format(s: Settings, work_format: str, wanted: bool) -> None:
    """A work format taken or left out, the way a sub-niche is (set_sub):
    with every format wanted, taking one narrows the choice to it; ALL, or
    the last one taken off, is every format again — none at all is the
    vacancies turned off, a screen before, so no choice here sends nothing."""
    every = list(facts.WORK_FORMATS)
    if work_format == ALL:
        s.exclude_formats = []
        return
    whole = not s.exclude_formats
    wanted_now = set() if whole else set(every) - set(s.exclude_formats)
    wanted_now = wanted_now | {work_format} if wanted else wanted_now - {work_format}
    if not wanted_now or len(wanted_now) == len(every):
        s.exclude_formats = []
    else:
        s.exclude_formats = [f for f in every if f not in wanted_now]


def set_market(s: Settings, m: Market, leave_out: bool) -> None:
    countries, currencies = set(s.exclude_countries), set(s.exclude_currencies)
    own = {m.currency} - {None}
    if leave_out:
        countries.add(m.country)
        currencies |= own
    else:
        countries.discard(m.country)
        currencies -= own
    # Offered markets in their order first, then any code set some other way.
    offered = [x.currency for x in MARKETS if x.currency is not None]
    s.exclude_countries = [x.country for x in MARKETS if x.country in countries] + sorted(
        countries - {x.country for x in MARKETS})
    s.exclude_currencies = [c for c in offered if c in currencies] + sorted(
        currencies - set(offered))


def set_home(s: Settings, key: str | None) -> None:
    """Where the user lives, a region of facts.REGIONS, or None: not said."""
    s.home_region = key if key in facts.REGIONS else None


def set_place(s: Settings, place: str, leave_out: bool) -> None:
    """A place a post may come from left out, or taken back. Sorted: the
    screens list the places in their own order, whatever this one is."""
    places = set(s.exclude_places)
    s.exclude_places = sorted(places | {place} if leave_out else places - {place})


# --- plans -------------------------------------------------------------------

DAY = 86400


@dataclass(frozen=True)
class Allows:
    """What a plan lets a user have."""

    # How many profiles are matched; those past it are kept, and matched
    # again once a plan allows them.
    profiles: int = 1
    # The budget, the salary, the work format, the country and currency and
    # the places' filters.
    filters: bool = True
    # Seconds each card waits before it goes.
    delay: int = 0
    # Cards a day at most; None is no limit.
    daily: int | None = None
    # Places (telegram._place) whose posts the plan does not get. A post seen
    # in another place too still comes from there.
    closed: tuple[str, ...] = ()
    # A group's plan: bought for a Telegram group, whose feed goes there, and
    # never a person's. A group gets cards only on a plan that says so.
    group: bool = False


DEFAULT_PLAN = "free"
# The language everyone was written to before there were two: what a user has
# until they are known to read another.
DEFAULT_LANG = "ru"
PLANS: dict[str, Allows] = {
    # Reddit is read through an API paid by the call, so it comes with the
    # dearer plans only (the owner, 2026-12-24).
    "free": Allows(profiles=1, delay=2 * 3600, daily=3, closed=("reddit",)),
    "plus": Allows(profiles=2, closed=("reddit",)),
    "pro": Allows(profiles=5),
    "team": Allows(profiles=7, group=True),
}
# What a new user gets for nothing once they finish the setup, and for how
# many days.
TRIAL_PLAN, TRIAL_DAYS = "plus", 5
# Pro for every person until PROMO_UNTIL, for the launch article (the owner,
# 2026-11-21; to 26.11 on 2026-11-24): 2026-11-26 16:00 Moscow time, 13:00 UTC. A person whose own
# plan allows less has Pro's allowances meanwhile (`User.allows`); the plan
# they hold, its end and what /tariff sells stay as they are, and a group's
# plan is its own. Past it, nothing is left of it.
PROMO_PLAN, PROMO_UNTIL = "pro", 1795698000
# (plan, months): US dollars. A month is 30 days, a year 365, and 0 months is
# a week: to try a plan for, at what a week and a half of its month costs (the
# owner, 2026-12-24), so a month is still the better buy.
PRICES: dict[tuple[str, int], float] = {
    ("plus", 0): 3.5, ("plus", 1): 10, ("plus", 3): 25, ("plus", 12): 100,
    ("pro", 0): 7, ("pro", 1): 20, ("pro", 3): 50, ("pro", 12): 200,
    ("team", 0): 17, ("team", 1): 49, ("team", 3): 129, ("team", 12): 490,
}
TERMS = {0: 7, 1: 30, 3: 90, 12: 365}
# Cyber Week (the owner, 2026-11-30): what a term is sold for until SALE_UNTIL,
# 2026-12-07 00:00 Kyiv time (22:00 UTC the day before), PRICES again after
# it by itself. The 3 and 12 months keep PRICES' ratio to the month. Only
# what is charged and shown: what a plan's days are worth against another's
# (`extend`) and which plans are on offer stay PRICES'. An invoice keeps the
# sum it was opened with, paid before or after the end.
SALE_UNTIL = 1796594400
SALE: dict[tuple[str, int], float] = {
    ("plus", 1): 2, ("plus", 3): 5, ("plus", 12): 20,
    ("pro", 1): 7, ("pro", 3): 17.5, ("pro", 12): 70,
    ("team", 1): 15, ("team", 3): 37.5, ("team", 12): 150,
}


def on_sale() -> bool:
    return time.time() < SALE_UNTIL


@dataclass(frozen=True)
class PromoCode:
    """A word that takes `percent` off one purchase of any plan, for `uses`
    people, until `until`. An admin makes it with /promo; a user applies it by
    sending it to the bot (store.promo_of). Not PROMO_UNTIL's Pro for
    everybody, which needs no word."""

    code: str      # as code_word reads it
    percent: int
    uses: int
    until: int     # unix time
    # The people it is spent by: who paid with it, or can yet - their invoice
    # with it is still open.
    taken: int = 0

    @property
    def live(self) -> bool:
        return time.time() < self.until and self.taken < self.uses


def code_word(text: str | None) -> str | None:
    """A promo code as it is kept - in capitals, whatever the user typed - or
    None for a text that cannot be one."""
    word = (text or "").strip().upper()
    return word if re.fullmatch(r"[A-Z\u0410-\u042f\u04010-9_-]{3,32}", word) else None


def price(plan: str, months: int, code: PromoCode | None = None) -> float:
    """What a term of a plan is sold for now, in US dollars: SALE's while it
    runs, PRICES' otherwise, less what `code` takes off. KeyError for a term
    not sold, as PRICES."""
    usd = SALE.get((plan, months), PRICES[(plan, months)]) if on_sale() else PRICES[(plan, months)]
    if code is None:
        return usd
    usd = round(usd * (100 - code.percent) / 100, 2)
    return int(usd) if usd == int(usd) else usd


def stars(plan: str, months: int, rate: int, code: PromoCode | None = None) -> int:
    """A term's price in Telegram Stars at `rate` Stars a dollar
    (STARS_PER_USD): its dollars now (`price`), turned into whole Stars."""
    return max(1, round(price(plan, months, code) * rate))


def plans() -> tuple[str, ...]:
    """The plans there are, by name: what /plan may set. Which of them allows
    what is `allows`'s alone."""
    return tuple(PLANS)


def more_profiles(n: int) -> list[tuple[int, str]]:
    """The person's plans that match more than `n` profiles, as (how many,
    the cheapest plan with that many), fewest first: where a user out of
    profiles is pointed. A group's plan is no person's to buy."""
    more: dict[int, str] = {}
    for plan in PLANS:
        a = PLANS[plan]
        if not a.group and a.profiles > n:
            more.setdefault(a.profiles, plan)
    return sorted(more.items())


def paid_places() -> list[str]:
    """The places some plan does not get (`Allows.closed`)."""
    return list(dict.fromkeys(place for a in PLANS.values() for place in a.closed))


def opens(place: str) -> list[str]:
    """The plans that get the posts of `place`, cheapest first: where a user
    whose plan does not is pointed."""
    return [plan for plan, a in PLANS.items() if place not in a.closed]


def allows(plan: str | None) -> Allows:
    """The one place that decides what a plan allows. A plan nobody knows —
    one an older or a newer version wrote — gets the default plan's, so a
    user is never left with nothing over a name."""
    found = PLANS.get(plan or DEFAULT_PLAN)
    if found is None:
        log.warning("unknown plan %r, treated as %r", plan, DEFAULT_PLAN)
        return PLANS[DEFAULT_PLAN]
    return found


def ends(plan: str | None) -> bool:
    """Whether a plan runs out: every plan but the default one is bought or
    given for a term, and a user whose term is over falls back to it."""
    return (plan or DEFAULT_PLAN) != DEFAULT_PLAN


def extend(plan: str, until: int | None, bought: str, term: int, at: int
           ) -> tuple[str, int | None]:
    """The plan and when it ends after `term` seconds of `bought` are paid
    for (or a waiting plan started, `User.next_plan`) at `at`. What is left
    of a plan still running carries over: the same plan's
    days are added on, another's are turned into days of this one at the
    ratio of their monthly prices — an upgrade mid-term loses nothing, and
    the trial's days count as `plus`'s. A plan with no end (set by /plan) has
    nothing to carry: the paid term starts now. A plan cheaper than the one
    running never replaces it: its days are added to the dearer one's at the
    same ratio."""
    old, new = PRICES.get((plan, 1)), PRICES.get((bought, 1))
    running = ends(plan) and (until is None or until > at)
    if running and old and new and old > new:
        # A cheaper plan paid while a dearer one runs — an invoice opened
        # before an upgrade, paid after it: never a step down. The dearer
        # plan keeps running, longer by the payment's worth of it; one with
        # no end has nothing to lengthen.
        return plan, None if until is None else until + term * new // old
    left = max(0, until - at) if until is not None and ends(plan) else 0
    if left and plan != bought:
        left = left * old // new if old and new else 0
    return bought, at + left + term


def waits(plan: str, until: int | None, waiting: str | None, bought: str, at: int,
          trial: bool) -> bool:
    """Whether a payment for `bought` waits for the plan running to end
    rather than replacing it now (the owner, 2026-11-30): a dearer plan
    bought on the trial, which runs its days first, then `bought` for its
    whole term — or more of the plan already waiting. The plan running
    itself is lengthened as always, and the waiting one starts later by as
    much. Anything else replaces the plan now (`extend`).
    ponytail: one plan waits at a time; a third plan bought while one waits
    replaces the running one now, and the waiting one still follows it."""
    if waiting is not None:
        return bought == waiting
    return (trial and until is not None and until > at
            and PRICES.get((bought, 1), 0) > PRICES.get((plan, 1), 0))


# --- the setup, as the owner's funnel counts it -------------------------------

# How far into the setup a user got, by the index kept in `users.reached`:
# pressed /start, then saw the sections, the niches, the sub-niches, the
# summary, and pressed «Готово». The filters are no step: they are offered
# on the summary and answered by their defaults. The indexes are stored, so
# a step is added at the end or not at all; the screens that count as each
# are the bot's to say (account.STEP_OF).
STEPS = ("start", "sections", "niches", "subs", "summary", "done")
DONE_STEP = len(STEPS) - 1


# --- the record --------------------------------------------------------------

@dataclass
class User:
    """One row of `users`: whoever pressed /start. The id is Telegram's, and
    it is also their DM's chat id. Or one row of `groups`, a group's feed
    (`group` is its id): see the module docstring."""

    id: int
    name: str | None = None
    username: str | None = None
    joined: int = 0
    # The last command or tap.
    active: int = 0
    # The profile this record is a view of (`profile`, its id; 0 before the
    # user has one): their first, unless `view` picked another.
    settings: Settings = field(default_factory=Settings)
    profile: int = 0
    # Every profile, (id, settings), oldest first. Only the first
    # `allows.profiles` are matched.
    profiles: list[tuple[int, Settings]] = field(default_factory=list)
    # Finished setup with «Готово» at least once. Until then nothing is sent.
    set_up: bool = False
    # The furthest step of the setup they saw, an index of STEPS.
    reached: int = 0
    paused: bool = False
    # /stop: nothing is sent and the settings are kept; /start or /resume
    # undoes it.
    stopped: bool = False
    banned: bool = False
    # False once Telegram refused a message because they blocked the bot;
    # true again with their next command or tap.
    reachable: bool = True
    plan: str = DEFAULT_PLAN
    # When a paid plan or the trial ends; None for `free`, and for a plan
    # /plan set with no end.
    paid_until: int | None = None
    # A plan paid for on the trial, and its seconds, that starts when the
    # plan running ends (`waits`) — or at once, with «⚡ сейчас».
    next_plan: str | None = None
    next_term: int = 0
    # A subscriber of the feed before there were settings, carried over.
    legacy: bool = False
    # When the invitation to set up went to a legacy user — or when they came
    # back on their own: either way they are not invited again.
    invited: int | None = None
    # The language the bot writes to them in (DEFAULT_LANG, or one the bot's
    # texts have words for); a group is written to in its owner's.
    lang: str = DEFAULT_LANG
    # A group's feed: its id in `groups` (0 for a person), who pays for it,
    # and whether the bot is in the group and may write there — `reachable`
    # is both at once.
    group: int = 0
    owner: int = 0
    present: bool = True
    can_post: bool = True
    # A group's chat with topics, the topic its feed goes to (0: General) and
    # that topic's name as /here saw it.
    forum: bool = False
    thread: int = 0
    thread_name: str | None = None

    @property
    def gets_cards(self) -> bool:
        """Whether anything is sent to them at all, before what is matched. A
        group only while its plan is a group's: once Team ends, nothing."""
        return (self.set_up and self.reachable
                and not (self.paused or self.stopped or self.banned)
                and (self.allows.group or not self.group))

    @property
    def takes_messages(self) -> bool:
        """Whether a message that is not a card — a broadcast — is sent to
        them: they have not stopped the bot, been banned or blocked it. A pause
        is of the cards, and setup is not needed to be told what is new."""
        return self.reachable and not (self.stopped or self.banned)

    @property
    def allows(self) -> Allows:
        return PLANS[PROMO_PLAN] if self.promoted else allows(self.plan)

    @property
    def promoted(self) -> bool:
        """Whether this person is on Pro for nothing until PROMO_UNTIL: a
        person, not a group, whose own plan allows less than Pro."""
        return (not self.group and time.time() < PROMO_UNTIL
                and allows(self.plan) != PLANS[PROMO_PLAN])

    @property
    def every_profile(self) -> list[tuple[int, Settings]]:
        """Every profile, (id, settings): the one viewed alone for a record
        made by hand with no list of them."""
        return self.profiles or [(self.profile, self.settings)]

    @property
    def active_profiles(self) -> list[Settings]:
        """The profiles their plan has them matched on: the oldest first."""
        return [s for _, s in self.every_profile[:self.allows.profiles]]

    def frozen(self, profile: int) -> bool:
        """A profile kept past what the plan allows: shown, and not matched."""
        ids = [i for i, _ in self.every_profile]
        return profile in ids and ids.index(profile) >= self.allows.profiles

    def view(self, profile: int) -> "User | None":
        """This user with `settings` of another of their profiles; None when
        they have no profile by that id (deleted since)."""
        found = dict(self.every_profile).get(profile)
        return None if found is None else replace(self, settings=found, profile=profile)

    @property
    def wanted(self) -> Settings:
        """Every section and niche their matched profiles have, as one
        Settings: what a card counts under in their own numbers."""
        out = Settings()
        for s in self.active_profiles:
            out.sections = [k for k in facts.SECTIONS if k in out.sections or k in s.sections]
            for niche, subs in s.niches.items():
                out.niches.setdefault(niche, subs)
        return out
