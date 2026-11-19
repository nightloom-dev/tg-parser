"""What a user of the feed is and what they want sent: the record kept for
everyone who pressed /start, their settings, and what a plan allows.

Platform-neutral, like the catalog of niches. The store keeps these
(`store.py`, the `users` table), the bot draws the screens that change them
(`delivery/account.py`), and the matching holds them against what was read out
of each post (`facts.py`), with no model asked. Every key and code a setting
holds is the payload's own, so the two compare directly:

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
  exclude_places      [place, ...] — where a post came from, as the bot names
                      it (telegram._place: "telegram", "reddit", "hn",
                      "boards", "linkedin", "mail"); compared with the place
                      the caller gives the matching, since nothing here
                      names a platform. Never every place the bot reads:
                      its screen refuses the last one

The choices the screens offer — the budgets, the salaries, the countries and
currencies to leave out — are here too, each list in one place: a new threshold or a new
country is a line here and nothing else.

What a plan allows is decided by `allows` and nowhere else. There is one plan,
`free`, and it allows everything; a paid plan is an entry in `PLANS` plus a
way to pay, and the code that reads `allows(...)` does not change.
"""

import json
import logging
from dataclasses import asdict, dataclass, field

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
    since a post may name either without the other."""

    country: str   # ISO 3166-1 alpha-2
    currency: str  # ISO 4217
    # What the bot shows, in Russian.
    label: str
    flag: str
    sign: str


# What the screens offer to leave out. Nothing is left out by default.
MARKETS: tuple[Market, ...] = (
    Market("RU", "RUB", "Россия", "🇷🇺", "₽"),
    Market("BY", "BYN", "Беларусь", "🇧🇾", "Br"),
    Market("UA", "UAH", "Украина", "🇺🇦", "₴"),
    Market("KZ", "KZT", "Казахстан", "🇰🇿", "₸"),
)
_MARKET = {m.country: m for m in MARKETS}


def market(country: str) -> Market | None:
    return _MARKET.get(country)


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
        return m.country in self.exclude_countries or m.currency in self.exclude_currencies


def _strings(value: object) -> list[str]:
    if not isinstance(value, list | tuple):
        return []
    return list(dict.fromkeys(str(v) for v in value if isinstance(v, str) and v))


# The changes a screen makes, one per button. Each sets what the button
# offers — a section on, a sub-niche off — rather than flipping it, so a tap
# on a screen drawn before the last change does what it says and no more.

def set_section(s: Settings, section: str, on: bool) -> None:
    chosen = set(s.sections) | {section} if on else set(s.sections) - {section}
    s.sections = [k for k in facts.SECTIONS if k in chosen]


def set_niche(s: Settings, niche: str, on: bool) -> None:
    """A niche turned on is taken whole: the fastest setup is the one where
    the next screen already says «все», and narrowing it is a tap per
    sub-niche. One already on keeps its sub-niches."""
    if on:
        s.niches.setdefault(niche, ALL)
    else:
        s.niches.pop(niche, None)
    s.niches = {n.key: s.niches[n.key] for n in catalog.CATALOG if n.key in s.niches} | {
        k: v for k, v in s.niches.items() if k not in catalog.NICHES}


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
    if leave_out:
        countries.add(m.country)
        currencies.add(m.currency)
    else:
        countries.discard(m.country)
        currencies.discard(m.currency)
    # Offered markets in their order first, then any code set some other way.
    s.exclude_countries = [x.country for x in MARKETS if x.country in countries] + sorted(
        countries - {x.country for x in MARKETS})
    s.exclude_currencies = [x.currency for x in MARKETS if x.currency in currencies] + sorted(
        currencies - {x.currency for x in MARKETS})


def set_place(s: Settings, place: str, leave_out: bool) -> None:
    """A place a post may come from left out, or taken back. Sorted: the
    screens list the places in their own order, whatever this one is."""
    places = set(s.exclude_places)
    s.exclude_places = sorted(places | {place} if leave_out else places - {place})


# --- plans -------------------------------------------------------------------

@dataclass(frozen=True)
class Allows:
    """What a plan lets a user have."""

    # The sections they can turn on.
    sections: tuple[str, ...] = facts.SECTIONS
    # How many niches at once; None is no limit.
    niches: int | None = None
    # The budget, the salary, the work format, the country and currency and
    # the places' filters.
    filters: bool = True


DEFAULT_PLAN = "free"
PLANS: dict[str, Allows] = {
    "free": Allows(),
}


def plans() -> tuple[str, ...]:
    """The plans there are, by name: what /plan may set. Which of them allows
    what is `allows`'s alone."""
    return tuple(PLANS)


def allows(plan: str | None) -> Allows:
    """The one place that decides what a plan allows. A plan nobody knows —
    one an older or a newer version wrote — gets the default plan's, so a
    user is never left with nothing over a name."""
    found = PLANS.get(plan or DEFAULT_PLAN)
    if found is None:
        log.warning("unknown plan %r, treated as %r", plan, DEFAULT_PLAN)
        return PLANS[DEFAULT_PLAN]
    return found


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
    it is also their DM's chat id."""

    id: int
    name: str | None = None
    username: str | None = None
    joined: int = 0
    # The last command or tap.
    active: int = 0
    settings: Settings = field(default_factory=Settings)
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
    # A subscriber of the feed before there were settings, carried over.
    legacy: bool = False
    # When the invitation to set up went to a legacy user — or when they came
    # back on their own: either way they are not invited again.
    invited: int | None = None

    @property
    def gets_cards(self) -> bool:
        """Whether anything is sent to them at all, before what is matched."""
        return (self.set_up and self.reachable
                and not (self.paused or self.stopped or self.banned))

    @property
    def takes_messages(self) -> bool:
        """Whether a message that is not a card — a broadcast — is sent to
        them: they have not stopped the bot, been banned or blocked it. A pause
        is of the cards, and setup is not needed to be told what is new."""
        return self.reachable and not (self.stopped or self.banned)

    @property
    def allows(self) -> Allows:
        return allows(self.plan)
