"""Who a post is for: each user's profiles held against what was read out of
the post, with no model asked. A post goes to a user when one of the profiles
their plan has them matched on asks for it (`users.User.active_profiles`).

Platform-neutral, like the settings and the facts it compares. The payload's
keys are `facts.py`'s docstring, the settings' are `users.py`'s, and both use
the same keys and codes, so the comparison is direct:

  section     the post's `section` is one of the profile's `sections`
  niche       some niche of the post is one of the user's, and for it the
              user takes the whole niche ("*"), or the post names no
              sub-niche of it (`[]`: it could not be told), or the two share
              a sub-niche. A post with no niche at all (`{}`) reaches nobody
  place       some place the post came from — its own, or a repost's folded
              into it — is not in `exclude_places`. The places are the
              caller's to give (telegram._places_of): nothing here names a
              platform, and LinkedIn's alerts come by mail but are no
              forum's. A post given no place is left out by none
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
  only_from   the post's `only_from` — the regions it takes performers from
              — is empty, or names the user's `home_region`. With no home
              region said, only a post that takes nobody but a one-country
              region's (users.ONE_COUNTRY: "US only") whose country the user
              left out is kept from them

  plan        some place the post came from, of those the user keeps, is one
              their plan gets (`users.Allows.closed`: Reddit's posts are not
              every plan's). Asked last, so what it keeps back is what the
              user would have had on a plan that gets that place

The place, the budget, the salary, the format, the country and the region
filters apply only when the user's plan has them (`users.allows`). `why_not`
names the first of these a post fails, in the order above, for one profile,
and `why_not_user` for all of a user's (/me says what their filters kept
from them); `fits` is that there is none. Whether anything is sent to the
user at all — set up, not paused, stopped, banned or unreachable — is
`User.gets_cards`, and `wants` asks it first.

Some posts go to nobody whoever the users are (`deliverable`): a doubtful one
(tier B), one an older version kept from every chat (`hidden`), and one with
no niche of the catalog. They are stored and counted, and /last shows them to
the admins.
"""

from collections.abc import Collection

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
# fails. The ones a user set themselves and can loosen are FILTERS; PLAN is
# loosened by another plan alone.
SECTION, NICHE, PLAN = "section", "niche", "plan"
FILTERS = ("place", "budget", "no_budget", "salary", "no_salary", "format", "country",
           "currency", "only_from")


def why_not(settings: users.Settings, payload: dict,
            allows: users.Allows | None = None, places: Collection[str] = (),
            read: Collection[str] = ()) -> str | None:
    """The first filter of `settings`, one profile, the post fails — SECTION,
    NICHE, one of FILTERS or PLAN — on a plan that allows `allows` (the default
    plan's when None), for a post that came from `places` on a host that
    reads `read`; None when it is one of those they ask for. Pure: the
    user's state and the post's tier are `wants`' and `deliverable`'s."""
    allows = allows or users.allows(None)
    section = facts.section(payload)
    if section not in settings.sections:
        return SECTION
    if not any(_niche_fits(settings.niches[n], subs)
               for n, subs in niches_of(payload).items() if n in settings.niches):
        return NICHE
    closed = set(allows.closed)
    out = set(settings.exclude_places) if allows.filters else set()
    if read and not set(read) - out - closed:
        # Nothing this host reads is left to them: their choice of places is
        # not held to, rather than ending the feed.
        out = set()
    if places and set(places) <= out:
        return "place"
    if allows.filters and (failed := _filtered(settings, payload, section)):
        return failed
    return PLAN if places and set(places) <= out | closed else None


def _filtered(settings: users.Settings, payload: dict, section: str) -> str | None:
    """The first of the filters on what the post itself says that it fails."""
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
    if only := only_from(payload):
        if settings.home_region is not None:
            if settings.home_region not in only:
                return "only_from"
        elif all(users.ONE_COUNTRY.get(r) in settings.exclude_countries for r in only):
            return "only_from"
    return None


def only_from(payload: dict) -> set[str]:
    """The regions the post takes performers from; empty — anyone — for a
    post read before they were, or with anything but a list of them."""
    found = payload.get("only_from")
    return {r for r in found if r in facts.REGIONS} if isinstance(found, list) else set()


def fits(settings: users.Settings, payload: dict, allows: users.Allows | None = None,
         places: Collection[str] = (), read: Collection[str] = ()) -> bool:
    """Whether a post from `places` is one of those `settings` ask for."""
    return why_not(settings, payload, allows, places, read) is None


# The reasons in the order why_not tries them: the further one got, the
# closer the post came to being sent.
_ORDER = (SECTION, NICHE, *FILTERS, PLAN)


def why_not_user(user: users.User, payload: dict, places: Collection[str] = (),
                 read: Collection[str] = ()) -> str | None:
    """`why_not` for a user's matched profiles at once: None when one of
    them takes the post, and otherwise the reason of the one it came
    closest with — a budget under one profile's minimum says more than the
    section of another."""
    reasons = [why_not(s, payload, user.allows, places, read) for s in user.active_profiles]
    if not reasons or None in reasons:
        return None if reasons else SECTION
    return max(reasons, key=lambda r: _ORDER.index(r) if r in _ORDER else -1)


def wants(user: users.User, payload: dict, places: Collection[str] = (),
          read: Collection[str] = ()) -> bool:
    """Whether the card of this post, from `places`, goes to this user."""
    return (user.gets_cards and deliverable(payload)
            and why_not_user(user, payload, places, read) is None)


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
