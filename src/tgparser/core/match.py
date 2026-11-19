"""Who a post is for: each user's settings held against what was read out of
the post, with no model asked.

Platform-neutral, like the settings and the facts it compares. The payload's
keys are `facts.py`'s docstring, the settings' are `users.py`'s, and both use
the same keys and codes, so the comparison is direct:

  section     the post's `section` is one of the user's `sections` (and of
              what their plan allows)
  niche       some niche of the post is one of the user's, and for it the
              user takes the whole niche ("*"), or the post names no
              sub-niche of it (`[]`: it could not be told), or the two share
              a sub-niche. A post with no niche at all (`{}`) reaches nobody
  place       where the post came from is not in `exclude_places`. The
              place is the caller's to give (telegram._place): nothing here
              names a platform, and LinkedIn's alerts come by mail but are
              no forum's. A post given no place is left out by none
  budget      orders only: `budget_usd` at least the user's `min_budget_usd`,
              as stored — a rate is already a month of it; with no dollar
              figure, the user's `show_no_budget` decides
  salary      vacancies only, the same way: `budget_usd`, a month of the
              salary, at least `min_salary_usd`; with no dollar figure,
              `show_no_salary` decides
  format      vacancies only: the post's `work_format` is not in
              `exclude_formats`; a vacancy that names none is left out by
              none
  country     the post's `country` is not in `exclude_countries`, and its
  currency    `currency` not in `exclude_currencies`; a post that names
              neither is left out by neither

The place, the budget, the salary, the format and the country filters apply
only when the user's plan has them (`users.allows`). `why_not` names the first of these
a post fails, in the order above, for the user's own numbers (/me says what
their filters kept from them); `fits` is that there is none. Whether anything
is sent to the user at all — set up, not paused, stopped, banned or
unreachable — is `User.gets_cards`, and `wants` asks it first.

Some posts go to nobody whoever the users are (`deliverable`): a doubtful one
(tier B), one an older version kept from every chat (`hidden`), and one with
no niche of the catalog. They are stored and counted, and /last shows them to
the admins.
"""

from . import facts, users

# Tiers whose cards are stored, counted and drawn by /last for the admins, but
# sent to nobody. Tier B is doubtful: no reject reason, and no verbatim proof
# of the work either. Users judge a feed by its worst cards, and nothing is
# lost by holding these back, since each is counted `maybe` and kept.
UNSENT_TIERS = frozenset({"b"})


def niches_of(payload: dict) -> dict[str, list[str]]:
    """The post's {niche: [sub-niche, ...]}, or {} for one read with none, or
    before niches were."""
    found = payload.get("niches")
    if not isinstance(found, dict):
        return {}
    return {str(n): [str(s) for s in subs] if isinstance(subs, list) else []
            for n, subs in found.items()}


def deliverable(payload: dict) -> bool:
    """Whether the post goes to anyone at all, before any user's settings."""
    return (payload.get("tier") not in UNSENT_TIERS and not payload.get("hidden")
            and bool(niches_of(payload)))


def _niche_fits(mine: str | list[str] | None, subs: list[str]) -> bool:
    if mine is None:
        return False
    if mine == users.ALL or not subs:
        return True
    return bool(set(subs) & set(mine))


def _dollars(payload: dict) -> int | float | None:
    usd = payload.get("budget_usd")
    return usd if isinstance(usd, int | float) and not isinstance(usd, bool) else None


# What keeps a post from a user, as `why_not` names it: the first filter it
# fails. The ones a user set themselves and can loosen are FILTERS.
SECTION, NICHE = "section", "niche"
FILTERS = ("place", "budget", "no_budget", "salary", "no_salary", "format", "country",
           "currency")


def why_not(settings: users.Settings, payload: dict,
            allows: users.Allows | None = None, place: str = "") -> str | None:
    """The first filter of `settings` the post fails — SECTION, NICHE or one
    of FILTERS — on a plan that allows `allows` (the default plan's when
    None), for a post from `place`; None when it is one of those they ask
    for. Pure: the user's state and the post's tier are `wants`' and
    `deliverable`'s."""
    allows = allows or users.allows(None)
    section = facts.section(payload)
    if section not in settings.sections or section not in allows.sections:
        return SECTION
    chosen = list(settings.niches)
    if allows.niches is not None:
        chosen = chosen[:allows.niches]
    if not any(_niche_fits(settings.niches[n], subs)
               for n, subs in niches_of(payload).items() if n in chosen):
        return NICHE
    if not allows.filters:
        return None
    if place and place in settings.exclude_places:
        return "place"
    usd = _dollars(payload)
    if section == "order":
        if usd is None and not settings.show_no_budget:
            return "no_budget"
        if usd is not None and usd < settings.min_budget_usd:
            return "budget"
    else:
        if usd is None and not settings.show_no_salary:
            return "no_salary"
        if usd is not None and usd < settings.min_salary_usd:
            return "salary"
        if (work_format := payload.get("work_format")) and work_format in settings.exclude_formats:
            return "format"
    if (country := payload.get("country")) and country in settings.exclude_countries:
        return "country"
    if (currency := payload.get("currency")) and currency in settings.exclude_currencies:
        return "currency"
    return None


def fits(settings: users.Settings, payload: dict, allows: users.Allows | None = None,
         place: str = "") -> bool:
    """Whether a post from `place` is one of those `settings` ask for."""
    return why_not(settings, payload, allows, place) is None


def wants(user: users.User, payload: dict, place: str = "") -> bool:
    """Whether the card of this post, from `place`, goes to this user."""
    return (user.gets_cards and deliverable(payload)
            and fits(user.settings, payload, user.allows, place))


def recipients(people: list[users.User], payload: dict, place: str = "") -> list[users.User]:
    """Of `people`, those the post from `place` goes to, in the order given."""
    if not deliverable(payload):
        return []
    return [u for u in people if wants(u, payload, place)]


def counted(settings: users.Settings, payload: dict, what: str, place: str = "") -> list[str]:
    """What one card or one mark counts as in the user's own numbers
    (store.user_days): `what` itself, `what:<section>`, `what:niche:<key>`
    for each niche of the post that is one of the user's — every niche of the
    post when none is (an order from before niches, or a setting since
    changed), so a card is never counted under no niche at all — and
    `what:src:<place>`, where it came from, when the caller names it: a
    platform is the bot's to name, not this module's."""
    mine = [n for n in niches_of(payload) if n in settings.niches] or list(niches_of(payload))
    return [what, f"{what}:{facts.section(payload)}", *(f"{what}:niche:{n}" for n in mine),
            *([f"{what}:src:{place}"] if place else [])]
