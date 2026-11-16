"""Who a post goes to: each user's settings against what was read out of it.

Run through test_pipeline.py at the repo root.
"""

import asyncio

from src.tgparser.core import match, store, users
from src.tgparser.core.config import cfg
from src.tgparser.delivery import telegram as bot
from tests.helpers import forget_users, patched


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
    ("a vacancy's salary is not held to the minimum", _settings(min_budget_usd=1000),
     _post(tier="v", section="vacancy", budget_usd=300), True),
    ("a vacancy with no salary to a user who hides orders without one",
     _settings(show_no_budget=False), _post(tier="v", section="vacancy", budget_usd=None), True),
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
     _post(tier="v", section="vacancy", country="RU"), False),
]


def test_each_setting_lets_through_exactly_what_it_says():
    for what, settings, payload, expected in CASES:
        assert match.fits(settings, payload) is expected, what
        user = users.User(id=1, settings=settings, set_up=True)
        assert match.wants(user, payload) is expected, what


def test_some_posts_go_to_nobody_whatever_the_settings():
    """A doubtful card, one an older version kept from every chat, and one
    with no niche are stored and counted and sent to nobody."""
    anything = _settings()
    user = users.User(id=1, settings=anything, set_up=True)
    for what, payload in (("doubtful", _post(tier="b")), ("hidden", _post(hidden="старый фильтр")),
                          ("no niche", _post(niches={}))):
        assert not match.deliverable(payload), what
        assert not match.wants(user, payload) and match.recipients([user], payload) == [], what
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
    orders_only = users.Allows(sections=("order",))
    assert not match.fits(_settings(), _post(tier="v", section="vacancy"), orders_only)
    one = users.Allows(niches=1)
    assert not match.fits(_settings(niches={"dev": users.ALL, "design": users.ALL}),
                          _post(niches={"design": []}), one), "past the plan's number of niches"


def test_what_a_card_counts_as_for_its_user():
    """The user's own numbers: the card, its section, and the niches of the
    post that are the user's — all of the post's when none is."""
    assert match.counted(_settings(), _post(niches={"dev": ["backend"], "design": []}),
                         "cards") == ["cards", "cards:order", "cards:niche:dev"]
    assert match.counted(_settings(niches={"video": users.ALL}),
                         _post(tier="v", section="vacancy", niches={"dev": []}), "pitched") \
        == ["pitched", "pitched:vacancy", "pitched:niche:dev"]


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
            "a dev vacancy": (_post(tier="v", section="vacancy", budget_usd=None),
                              {6201, 6202, 6204, 6205}),
            "a video order with no niche read": (_post(niches={}), set()),
            "a doubtful dev order": (_post(tier="b"), set()),
        }
        for what, (payload, expected) in posts.items():
            got = {u for u in bot._destinations(payload) if u in people}
            assert got == expected, (what, got)

        # Through the bot: the card of the logo order reaches the logo user alone.
        sent = []

        async def send(chat_id, thread_id, text, markup=None):
            sent.append(chat_id)
            return type("M", (), {"message_id": len(sent)})()

        order_id = store.insert_order("match fixture logo", _post(niches={"design": ["brand"]},
                                                                  title="Логотип"), ["l"])
        with patched(bot, "_send", send), patched(cfg, "dry_run", False):
            asyncio.run(bot.deliver(order_id, store_payload(order_id), ["l"]))
        assert [c for c in sent if c in people] == [6203]
    finally:
        forget_users(*people)


def store_payload(order_id: int) -> dict:
    import json
    return json.loads(store.get_order(order_id)["payload"])
