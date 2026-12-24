"""Who a post goes to: each user's settings against what was read out of it.

Run through test_pipeline.py at the repo root.
"""

import asyncio

from src.tgparser.core import match, store, users
from src.tgparser.core.config import cfg
from src.tgparser.delivery import telegram as bot
from tests.helpers import flush, forget_users, patched


def _settings(**over) -> users.Settings:
    """Both sections, development whole, any budget, nothing left out."""
    base = dict(sections=["order", "vacancy"], niches={"dev": users.ALL},
                min_budget_usd=0, show_no_budget=True)
    return users.Settings(**(base | over))


def _post(**over) -> dict:
    """A clean order in backend development, $500, from Germany in euros."""
    base = dict(tier="a", section="order", niches={"dev": ["backend"]}, budget="€460",
                budget_usd=500, budget_per="project", currency="EUR", country="DE")
    return base | over


def _vacancy(**over) -> dict:
    """A clean vacancy in backend development, $3 000 a month, remote."""
    return _post(**(dict(tier="v", section="vacancy", budget="$3 000", budget_usd=3000,
                         budget_per="month", currency="USD", country=None,
                         work_format="remote") | over))


def _leaving_out(country: str) -> dict:
    """The two lists a tap on the country's button leaves."""
    s = users.Settings()
    users.set_market(s, users.market(country), True)
    return dict(exclude_countries=s.exclude_countries, exclude_currencies=s.exclude_currencies)


# (what it checks, the user's settings, the post, whether it goes to them)
CASES = [
    # the section
    ("an order to a user of both sections", _settings(), _post(), True),
    ("an order to a vacancies-only user", _settings(sections=["vacancy"]), _post(), False),
    ("a vacancy to a vacancies-only user", _settings(sections=["vacancy"]),
     _post(tier="v", section="vacancy"), True),
    ("a vacancy to an orders-only user", _settings(sections=["order"]),
     _post(tier="v", section="vacancy"), False),
    ("an order stored before sections, read by its tier", _settings(sections=["vacancy"]),
     _post(tier="v", section=None), True),
    # the niche and its sub-niches
    ("a niche taken whole", _settings(niches={"dev": users.ALL}), _post(), True),
    ("a niche nobody chose", _settings(niches={"design": users.ALL}), _post(), False),
    ("a sub-niche of the user's", _settings(niches={"dev": ["backend", "bots"]}), _post(), True),
    ("a sub-niche not of the user's", _settings(niches={"dev": ["bots"]}), _post(), False),
    ("no sub-niche told: every user of the niche", _settings(niches={"dev": ["bots"]}),
     _post(niches={"dev": []}), True),
    ("two niches, the second the user's", _settings(niches={"video": ["editing"]}),
     _post(niches={"design": ["brand"], "video": ["editing", "motion"]}), True),
    ("two niches, neither the user's", _settings(niches={"video": ["shorts"]}),
     _post(niches={"design": ["brand"], "video": ["editing"]}), False),
    ("no niche at all reaches nobody", _settings(niches={n: users.ALL for n in
                                                         ("dev", "design", "video")}),
     _post(niches={}), False),
    ("an order from before niches reaches nobody", _settings(), _post(niches=None), False),
    # the budget, orders only
    ("a budget over the minimum", _settings(min_budget_usd=300), _post(budget_usd=500), True),
    ("a budget at the minimum", _settings(min_budget_usd=300), _post(budget_usd=300), True),
    ("a budget under the minimum", _settings(min_budget_usd=1000), _post(budget_usd=500), False),
    ("any budget takes a small one", _settings(min_budget_usd=0), _post(budget_usd=5), True),
    ("a monthly rate's month counts", _settings(min_budget_usd=1000),
     _post(budget="$40/hour", budget_usd=6400, budget_per="hour"), True),
    ("no budget, shown", _settings(min_budget_usd=300, show_no_budget=True),
     _post(budget=None, budget_usd=None), True),
    ("no budget, not shown", _settings(show_no_budget=False),
     _post(budget=None, budget_usd=None), False),
    ("a budget with no currency counts as none", _settings(show_no_budget=False),
     _post(budget="40к", budget_usd=None, currency=None), False),
    ("a vacancy's salary is not held to the orders' minimum", _settings(min_budget_usd=1000),
     _post(tier="v", section="vacancy", budget_usd=300), True),
    ("a vacancy with no salary to a user who hides orders without one",
     _settings(show_no_budget=False), _post(tier="v", section="vacancy", budget_usd=None), True),
    # the salary, vacancies only
    ("a salary over the minimum", _settings(min_salary_usd=2000), _vacancy(budget_usd=3000), True),
    ("a salary at the minimum", _settings(min_salary_usd=2000), _vacancy(budget_usd=2000), True),
    ("a salary under the minimum", _settings(min_salary_usd=2000), _vacancy(budget_usd=1500),
     False),
    ("a year's salary counts by its month", _settings(min_salary_usd=5000),
     _vacancy(budget="$120k/year", budget_usd=10000, budget_per="year"), True),
    ("no salary, shown", _settings(min_salary_usd=2000, show_no_salary=True),
     _vacancy(budget=None, budget_usd=None), True),
    ("no salary, not shown", _settings(show_no_salary=False),
     _vacancy(budget=None, budget_usd=None), False),
    ("an order's budget is not held to the salaries' minimum", _settings(min_salary_usd=5000),
     _post(budget_usd=300), True),
    ("an order with no budget to a user who hides vacancies without a salary",
     _settings(show_no_salary=False), _post(budget=None, budget_usd=None), True),
    # the work format, vacancies only
    ("a format the user takes", _settings(exclude_formats=["office"]),
     _vacancy(work_format="remote"), True),
    ("a format left out", _settings(exclude_formats=["office", "hybrid"]),
     _vacancy(work_format="hybrid"), False),
    ("no format named is left out by nothing", _settings(exclude_formats=["office", "hybrid"]),
     _vacancy(work_format=None), True),
    ("an order is not held to the format", _settings(exclude_formats=["office"]),
     _post(work_format="office"), True),
    # the country and the currency
    ("a country left out", _settings(exclude_countries=["DE"]), _post(), False),
    ("a currency left out", _settings(exclude_currencies=["EUR"]), _post(), False),
    ("rubles left out, in euros from Germany", _settings(exclude_countries=["RU"],
                                                         exclude_currencies=["RUB"]),
     _post(), True),
    ("rubles left out, the post in rubles from nowhere named",
     _settings(exclude_currencies=["RUB"]), _post(currency="RUB", country=None), False),
    ("no country and no currency are left out by nothing",
     _settings(exclude_countries=["RU"], exclude_currencies=["RUB"]),
     _post(country=None, currency=None, budget_usd=None), True),
    ("a vacancy from a country left out", _settings(exclude_countries=["RU"]),
     _post(tier="v", section="vacancy", country="RU"), False),    ("the USA left out, a US client", _settings(**_leaving_out("US")),
     _post(country="US", currency="USD"), False),
    ("the USA left out, dollars from Germany", _settings(**_leaving_out("US")),
     _post(currency="USD"), True),
    ("the USA left out, dollars from nowhere named", _settings(**_leaving_out("US")),
     _post(country=None, currency="USD"), True),
    # who may take it: the regions the post takes performers from
    ("US only, to a user in Europe", _settings(home_region="eu"),
     _post(only_from=["us"]), False),
    ("US only, to a user in the USA", _settings(home_region="us"),
     _post(only_from=["us"]), True),
    ("US or Canada, to a user in Canada", _settings(home_region="ca"),
     _post(only_from=["us", "ca"]), True),
    ("anyone may take it, to a user in Europe", _settings(home_region="eu"),
     _post(only_from=[]), True),
    ("a post read before regions were", _settings(home_region="eu"), _post(), True),
    ("an only_from of the wrong shape is nobody kept out", _settings(home_region="eu"),
     _post(only_from="us"), True),
    ("a region the code does not know is nobody kept out", _settings(home_region="eu"),
     _post(only_from=["mars"]), True),
    ("US only, to a user who said nothing", _settings(), _post(only_from=["us"]), True),
    ("US only, to a user who left the USA out", _settings(**_leaving_out("US")),
     _post(only_from=["us"], country=None), False),
    ("US or Canada, to a user who left only the USA out", _settings(**_leaving_out("US")),
     _post(only_from=["us", "ca"], country=None), True),
    ("EU only, to a user who left the UK out", _settings(**_leaving_out("GB")),
     _post(only_from=["eu"], country=None), True),
]


def test_each_setting_lets_through_exactly_what_it_says():
    for what, settings, payload, expected in CASES:
        assert match.fits(settings, payload) is expected, what
        user = users.User(id=1, settings=settings, set_up=True)
        assert match.wants(user, payload) is expected, what


def test_why_not_names_the_first_filter_a_post_fails():
    """What /me counts as kept back by a filter: the filter's own name, the
    section and the niche before any of them, and nothing for a post that
    fits."""
    cases = [
        (_settings(), _post(), None),
        (_settings(sections=["vacancy"]), _post(), match.SECTION),
        (_settings(niches={"design": users.ALL}, min_budget_usd=1000), _post(), match.NICHE),
        (_settings(min_budget_usd=1000), _post(), "budget"),
        (_settings(show_no_budget=False), _post(budget_usd=None), "no_budget"),
        (_settings(min_salary_usd=5000), _vacancy(), "salary"),
        (_settings(show_no_salary=False), _vacancy(budget_usd=None), "no_salary"),
        (_settings(exclude_formats=["remote"]), _vacancy(), "format"),
        (_settings(exclude_countries=["DE"], exclude_currencies=["EUR"]), _post(), "country"),
        (_settings(exclude_currencies=["EUR"]), _post(), "currency"),
        # The budget before the country: one reason a post, the first.
        (_settings(min_budget_usd=1000, exclude_countries=["DE"]), _post(), "budget"),
        (_settings(home_region="cis"), _post(only_from=["eu"]), "only_from"),
        (_settings(home_region="cis", exclude_countries=["DE"]), _post(only_from=["eu"]),
         "country"),
        # Where it came from before what it pays.
        (_settings(exclude_places=["reddit"], min_budget_usd=1000), _post(), "place"),
    ]
    for settings, payload, expected in cases:
        assert match.why_not(settings, payload, users.allows("pro"), places=["reddit"]) \
            == expected, (settings, payload)
        assert expected in (None, match.SECTION, match.NICHE) or expected in match.FILTERS


def test_some_posts_go_to_nobody_whatever_the_settings():
    """A doubtful card, one an older version kept from every chat, and one
    with no niche are stored and counted and sent to nobody."""
    anything = _settings()
    user = users.User(id=1, settings=anything, set_up=True)
    for what, payload in (("doubtful", _post(tier="b")), ("hidden", _post(hidden="старый фильтр")),
                          ("no niche", _post(niches={}))):
        assert not match.deliverable(payload), what
        assert not match.wants(user, payload), what
    assert match.deliverable(_post()) and match.deliverable(_post(tier="v", section="vacancy"))


def test_only_users_who_get_cards_are_matched():
    """Paused, stopped, banned, unreachable and not set up: nothing, however
    well the post fits."""
    fits = _settings()
    states = {
        "gets cards": dict(set_up=True),
        "not set up": dict(set_up=False),
        "paused": dict(set_up=True, paused=True),
        "stopped": dict(set_up=True, stopped=True),
        "banned": dict(set_up=True, banned=True),
        "unreachable": dict(set_up=True, reachable=False),
    }
    for what, state in states.items():
        user = users.User(id=1, settings=fits, **state)
        assert match.wants(user, _post()) is (what == "gets cards"), what


def test_a_plan_without_filters_is_not_held_to_them():
    """What a plan does not offer is not applied, whatever the settings kept."""
    strict = _settings(min_budget_usd=1000, exclude_countries=["DE"])
    bare = users.Allows(filters=False)
    assert not match.fits(strict, _post())
    assert match.fits(strict, _post(), bare), "no budget or country filter on such a plan"
    picky = _settings(min_salary_usd=5000, show_no_salary=False, exclude_formats=["remote"])
    assert not match.fits(picky, _vacancy()) and match.fits(picky, _vacancy(), bare), \
        "nor a salary or a format filter"


def test_a_place_left_out_keeps_its_posts_from_the_user():
    """A user who left out a place gets nothing from it, and everything else
    as before. The places are the bot's to name: a post given none — a
    caller that knows no platform — is left out by none of them; one that
    came from two, the second a repost, by both or by neither."""
    no_reddit = _settings(exclude_places=["reddit"])
    user = users.User(id=1, settings=no_reddit, set_up=True)
    other = users.User(id=2, settings=_settings(), set_up=True, plan="pro")
    assert match.why_not(no_reddit, _post(), places=["reddit"]) == "place"
    assert not match.wants(user, _post(), ["reddit"]) and match.wants(user, _post(), ["hn"])
    assert match.wants(user, _post()), "no place named, none left out"
    assert match.wants(other, _post(), ["reddit"])
    assert match.wants(user, _vacancy(), ["telegram"]), "a vacancy the same way as an order"
    assert match.wants(user, _post(), ["reddit", "telegram"]), \
        "reposted somewhere they keep: theirs"
    assert not match.wants(users.User(id=3, set_up=True, settings=_settings(
        exclude_places=["reddit", "telegram"])), _post(), ["reddit", "telegram"])
    assert match.fits(no_reddit, _post(), users.Allows(filters=False), ["reddit"]), \
        "a plan without filters is not held to it either"


def test_reddit_s_posts_go_to_pro_and_team_alone():
    """A place a plan does not get (users.Allows.closed) keeps its posts from
    the plan's users, and says so only of what they would have had: a filter
    of their own is named first. A post seen in a place they get too, a
    repost's included, is theirs, unless they left that one out."""
    def user(plan: str, **settings) -> users.User:
        return users.User(id=1, settings=_settings(**settings), set_up=True, plan=plan)

    for plan, gets in (("free", False), ("plus", False), ("pro", True), ("team", True)):
        assert match.wants(user(plan), _post(), ["reddit"]) is gets, plan
        assert match.wants(user(plan), _post(), ["hn"]), plan
        assert match.wants(user(plan), _post(), ["reddit", "telegram"]), \
            f"{plan}: seen in Telegram too"
        assert match.wants(user(plan), _post()), "no place named, none closed"
        assert (match.why_not_user(user(plan), _post(), ["reddit"]) == match.PLAN) is not gets
    plus = user("plus", exclude_places=["telegram"], min_budget_usd=1000)
    assert match.why_not_user(plus, _post(budget_usd=2000), ["reddit", "telegram"]) == match.PLAN, \
        "Telegram is left out, and Reddit is what is left of it"
    assert match.why_not_user(plus, _post(), ["reddit"]) == "budget", "their own filter first"
    # Everything read but Reddit left out, back when their plan had it: held
    # to it, the feed would end, so the choice of places is not.
    only_reddit = user("plus", exclude_places=["telegram"])
    read = ["telegram", "reddit"]
    assert match.wants(only_reddit, _post(), ["telegram"], read)
    assert match.why_not_user(only_reddit, _post(), ["reddit"], read) == match.PLAN
    assert not match.wants(user("pro", exclude_places=["telegram"]), _post(), ["telegram"], read)
    assert users.paid_places() == ["reddit"] and users.opens("reddit") == ["pro", "team"]


def test_what_a_card_counts_as_for_its_user():
    """The user's own numbers: the card, its section, and the niches of the
    post that are the user's — all of the post's when none is."""
    assert match.counted(_settings(), _post(niches={"dev": ["backend"], "design": []}),
                         "cards") == ["cards", "cards:order", "cards:niche:dev"]
    assert match.counted(_settings(niches={"video": users.ALL}),
                         _post(tier="v", section="vacancy", niches={"dev": []}), "pitched") \
        == ["pitched", "pitched:vacancy", "pitched:niche:dev"]
    assert match.counted(_settings(), _post(), "cards", "reddit")[-1] == "cards:src:reddit", \
        "and where it came from, when the bot names it"


def test_each_new_order_reaches_exactly_the_users_it_matches():
    """Several users with settings of their own, and the posts each one gets:
    what the bot hands the card to is what the table above says."""
    people = {
        6201: _settings(),                                              # anything in dev
        6202: _settings(sections=["vacancy"]),                          # dev vacancies
        6203: _settings(niches={"design": ["brand"]}),                  # logos only
        6204: _settings(min_budget_usd=1000, show_no_budget=False),     # dev, $1000 and up
        6205: _settings(exclude_currencies=["RUB"], exclude_countries=["RU"]),  # no Russia
        6206: _settings(niches={"dev": ["bots"], "video": users.ALL}),  # bots and video
        6207: _settings(sections=["vacancy"], min_salary_usd=2000, show_no_salary=False,
                        exclude_formats=["office"]),   # dev vacancies, $2 000 and up, no office
    }
    try:
        for user_id, settings in people.items():
            store.join(user_id, f"Matched {user_id}")
            store.save_settings(user_id, settings)
            store.set_flag(user_id, "set_up", True)
        posts = {
            "a backend order, $500 in euros": (_post(), {6201, 6205}),
            "a bot order, no budget": (_post(niches={"dev": ["bots"]}, budget=None, budget_usd=None,
                                             currency=None, country=None), {6201, 6205, 6206}),
            "a dev order in rubles from Russia, $2 000": (
                _post(niches={"dev": []}, budget="180 000 ₽", budget_usd=2000, currency="RUB",
                      country="RU"), {6201, 6204, 6206}),
            "a logo order": (_post(niches={"design": ["brand"]}), {6203}),
            # The budget is not asked of a vacancy: 6204's minimum lets it by.
            # It names no salary, and 6207 hides those.
            "a dev vacancy": (_post(tier="v", section="vacancy", budget_usd=None),
                              {6201, 6202, 6204, 6205}),
            "a remote dev vacancy, $3 000 a month": (_vacancy(), {6201, 6202, 6204, 6205, 6207}),
            "the same in an office": (_vacancy(work_format="office"), {6201, 6202, 6204, 6205}),
            "the same for $1 000": (_vacancy(budget_usd=1000), {6201, 6202, 6204, 6205}),
            "a video order with no niche read": (_post(niches={}), set()),
            "a doubtful dev order": (_post(tier="b"), set()),
        }
        for what, (payload, expected) in posts.items():
            got = {u for u in bot._destinations(payload) if u in people}
            assert got == expected, (what, got)

        # Through the bot: the card of the logo order reaches the logo user alone.
        order_id = store.insert_order("match fixture logo", _post(niches={"design": ["brand"]},
                                                                  title="Логотип"), ["l"])
        with patched(cfg, "dry_run", False):
            asyncio.run(bot.deliver(order_id, store_payload(order_id), ["l"]))
            sent = [chat for chat, _, _ in flush()]
        assert [c for c in sent if c in people] == [6203]
    finally:
        forget_users(*people)


def store_payload(order_id: int) -> dict:
    import json
    return json.loads(store.get_order(order_id)["payload"])


def test_a_user_of_several_profiles_is_matched_on_any_and_told_the_closest_reason():
    orders = _settings(sections=["order"], min_budget_usd=1000)
    design = _settings(sections=["order"], niches={"design": users.ALL})
    user = users.User(id=1, set_up=True, plan="pro", profiles=[(1, design), (2, orders)])
    assert match.why_not_user(user, _post()) == "budget", \
        "the profile that came closest says why: its budget, not the other's niche"
    assert not match.wants(user, _post())
    assert match.wants(user, _post(budget_usd=2000)), "one profile that fits is enough"
    free = users.User(id=2, set_up=True, plan="free", profiles=[(1, design), (2, _settings())])
    assert not match.wants(free, _post()), "a profile past the plan's number is not matched"
    assert match.why_not_user(free, _post()) == "niche"


def test_a_profile_that_keeps_none_of_the_places_read_is_held_to_none():
    """Every place this host reads left out — SOURCES shrank to them — is no
    place filter at all, so a choice made when more were read cannot end a
    feed; one place kept is held to as usual."""
    s, pro = _settings(exclude_places=["reddit"]), users.allows("pro")
    assert match.why_not(s, _post(), pro, places=["reddit"], read=["reddit"]) is None
    assert match.why_not(s, _post(), pro, places=["reddit"], read=["reddit", "telegram"]) == "place"
    assert match.why_not(s, _post(), pro, places=["reddit"]) == "place", "no list read, held to it"
