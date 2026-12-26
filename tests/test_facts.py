"""What is read out of every post that gets through: the section, the niches,
the pay in dollars, the country and currency, a vacancy's company, format and
place — and the posts the strict gate still turns away.

Run through test_pipeline.py at the repo root.
"""

import asyncio
import json

from src.tgparser.core import facts, llm, pipeline, store
from src.tgparser.delivery import telegram as bot
from src.tgparser.delivery import texts
from tests.helpers import (
    _restart,
    _settle,
    answered,
    drain,
    journalled,
    post,
    provider,
    queued,
    quick_pipeline,
    stage_1_answers_all,
    wired,
)


def test_a_budget_reads_as_dollars_a_filter_can_compare():
    """However the post writes its pay, the filter gets one number in US
    dollars, or None when nothing can be compared. A rate is read as a month
    of it, so an order paid by the hour and one paid by the project can be
    held against the same minimum."""
    def read(budget, currency=None):
        got = facts.read({"budget": budget, "currency": currency})
        return got["budget_usd"], got["currency"], got["budget_per"]

    assert read("$500") == (500, "USD", "project")
    assert read("50 000 ₽") == (550, "RUB", "project")
    assert read("€1.500") == (1620, "EUR", "project"), "a dot before three digits groups thousands"
    assert read("300$/month") == (300, "USD", "month"), "a month's rate is that month"
    assert read(None) == (None, None, None) and read("") == (None, None, None), "no budget"
    assert read("договорная", "RUB") == (None, "RUB", None), "a currency with no figure is still one"

    assert read("$750–1500 фикс")[0] == 1500, "the top of a range: the client would pay it"
    assert read("от 100 000 до 150 000 ₽")[0] == 1650
    assert read("$40/час") == (6400, "USD", "hour"), "an hour is a 160th of a month"
    assert read("€80k per year") == (7200, "EUR", "year")
    assert read("$12.50/hour")[0] == 2000, "a decimal point is not a thousands one"
    assert read("2,5к ₽")[0] == 28 and read("50 т.р.")[0] == 550
    assert read("₹10 000 (≈ $115)")[:2] == (120, "INR"), "the first figure, in its own currency"
    assert read("$30/h, 20 hours/week")[0] == 4800, "a figure after the pay is not the pay"
    assert read("3000 бел. рублей")[1] == "BYN" and read("15 000 грн")[1] == "UAH"
    assert read("300 000 тг")[1] == "KZT" and read("1 500 000 сум")[1] == "UZS"
    assert read("за рубежом 4000")[:2] == (None, None), "«рубеж» is no ruble"
    assert read("40к") == (None, None, "project"), "no currency, nothing to compare"
    assert read("40к", "rur")[:2] == (440, "RUB"), "then the model's currency, its old code too"
    assert read("5000", "MXN")[:2] == (None, "MXN"), "a currency with no rate is still a fact"
    assert read("$500", "RUB")[1] == "USD", "the budget's own mark beats the model's code"


def test_facts_keep_only_what_the_code_knows():
    """A value the code does not know is None, never an error; a vacancy's
    own facts are read for a vacancy only."""
    got = facts.read({"section": "job", "country": "Россия", "work_format": "remote",
                      "company": "Acme", "location": "Berlin", "niches": {"design": ["brand"]}})
    assert got["section"] == "order", "when unsure, an order"
    assert got["country"] == "RU", "a country written as a model does"
    assert (got["work_format"], got["company"], got["location"]) == (None, None, None), \
        "an order has no company, format or place of its own"
    vacancy = facts.read({"section": "vacancy", "country": ["xx-yy", "uk"],
                          "work_format": "Удалённо", "company": "  Northwind\nLabs ",
                          "location": "x" * 101, "niches": ["video/editing"]})
    assert vacancy["country"] == "GB" and vacancy["work_format"] == "remote"
    assert vacancy["company"] == "Northwind Labs" and vacancy["location"] is None, \
        "a sentence in the place of a name is no name"
    assert vacancy["niches"] == {"video": ["editing"]}
    assert facts.read({"country": "EU1", "work_format": "sometimes", "currency": "rubles",
                       "budget": True})["country"] is None
    assert facts.read({"currency": "rubles"})["currency"] == "RUB"
    assert facts.section({"tier": "v"}) == "vacancy" and facts.section({"tier": "a"}) == "order", \
        "an order stored before sections were read says it by its tier"


def test_who_may_take_the_work_is_read_as_regions_and_never_narrower():
    """`only_from` is read as regions, in REGIONS' order, out of the codes,
    names and region words a model writes; and wherever it cannot be read
    whole it is [] — anyone — since a region misread keeps a post from the
    people it was meant for."""
    read = facts.regions_of
    assert read(["US"]) == ["us"] and read("usa") == ["us"] and read(["U.S."]) == ["us"]
    assert read(["CA", "US"]) == ["us", "ca"], "REGIONS' order"
    assert read("US/Canada") == read("US or CA") == ["us", "ca"], "a list written as a string"
    assert read(["DE", "FR", "UK"]) == ["eu"] and read(["EU"]) == ["eu"]
    assert read(["RU"]) == read(["Россия"]) == ["cis"]
    assert read(["CIS"]) == read("СНГ") == ["eu", "cis"], "«только СНГ» takes in Ukraine too"
    assert read(["Europe"]) == ["eu", "cis", "mena"], "Europe as a post says it: Tbilisi, Istanbul"
    assert read(["UA"]) == ["eu"] and read(["GE"]) == ["cis"] and read(["TR"]) == ["mena"]
    assert read(["APAC"]) == ["asia", "oceania"], "a region word read as widely as it is used"
    assert read(["EMEA"]) == ["eu", "cis", "mena", "africa"]
    assert read(["MENA"]) == read(["Africa"]) == ["mena", "africa"], \
        "a word that is a region's key too reads as widely as the word"
    assert read(["Asia"]) == ["cis", "asia"] and read(["Southeast Asia"]) == ["asia"]
    assert read(["North America"]) == ["us", "ca", "latam"], "Mexico is North America"
    assert read(["EUROPE", "AMERICA"]) == read(["Европа", "Америка"]) \
        == read("Europe or America") == ["us", "ca", "eu", "cis", "mena", "latam"], \
        "several places are every one of them, «Америка» the continent"
    assert read(["KZ", "UZ", "KG"]) == ["cis"] and read(["EU", "US"]) == ["us", "eu"]
    assert facts.country_code("America") == "US", "as a client's country, still the USA"
    for anyone in (None, [], "", ["worldwide"], ["US", "worldwide"], ["N/A"], "NA", ["no"],
                   ["null"], ["US only"], ["Latin America", "Spain"], ["XX"], 5, {"us": 1},
                   ["US", "ET"], "PT/MT"):
        assert read(anyone) == [], anyone
    assert read([None, "IN"]) == ["asia"], "what is not a string is not a place"
    assert facts.read({"only_from": ["US"]})["only_from"] == ["us"]
    assert facts.read({})["only_from"] == [], "an answer that says nothing takes anyone"
    assert facts.is_country("IN") and not facts.is_country("EU") and not facts.is_country("XX")
    every = [c for codes in facts._REGION_COUNTRIES.values() for c in codes.split()]
    assert len(every) == len(set(every)), "a country is in one region"
    assert set(facts._REGION_COUNTRIES) == set(facts.REGIONS)
    for word, regions in facts._REGION_ALIASES.items():
        assert word == word.upper() and set(regions) <= set(facts.REGIONS), word


# Five posts the feed is for, each with what a model would answer about it.
POSTS = {
    "design": (
        "Нужен логотип и фирменный стиль для кофейни «Зерно» в Москве: знак, цвета, "
        "шрифты. Бюджет 15 000 ₽.",
        {"section": "order", "niches": {"design": ["brand"]},
         "evidence": "логотип и фирменный стиль для кофейни", "title": "Логотип и стиль кофейни",
         "budget": "15 000 ₽", "currency": "RUB", "country": "RU",
         "description": "Разработать знак, палитру и шрифты для кофейни."}),
    "video": (
        "Looking for a video editor to cut 8 YouTube videos a month from raw footage. "
        "$300/month, US-based channel.",
        {"section": "order", "niches": {"video": ["editing"]},
         "evidence": "cut 8 YouTube videos a month", "title": "Монтаж 8 роликов для YouTube",
         "budget": "$300/month", "currency": "USD", "country": "US",
         "description": "Ежемесячный монтаж роликов для YouTube-канала из исходников."}),
    "frontend": (
        "Нужен фронтендер: сверстать личный кабинет на React по макету в Figma. €1.500, "
        "клиент из Германии.",
        {"section": "order", "niches": {"dev": ["frontend"]},
         "evidence": "сверстать личный кабинет на React", "title": "Личный кабинет на React",
         "budget": "€1.500", "currency": "EUR", "country": "DE", "stack": ["React", "Figma"],
         "description": "Вёрстка личного кабинета на React по готовому макету."}),
    "design_job": (
        "Ищем UI/UX-дизайнера в штат Northwind Labs: гибрид, Алматы, оклад 600 000 тенге, "
        "ДМС.",
        {"section": "vacancy", "niches": {"design": ["uiux"]}, "evidence": None,
         "title": "UI/UX-дизайнер в штат", "budget": "600 000 тенге", "currency": "KZT",
         "country": "KZ", "company": "Northwind Labs", "work_format": "hybrid",
         "location": "Алматы", "description": "Дизайн интерфейсов продукта в штате."}),
    "video_job": (
        "We're hiring a full-time motion designer and video editor for Reels and Shorts. "
        "Remote, $2,500/month, Acme Media.",
        {"section": "vacancy", "niches": {"video": ["shorts", "motion"]}, "evidence": None,
         "title": "Моушн-дизайнер и монтажёр в штат", "budget": "$2,500/month",
         "currency": "USD", "country": None, "company": "Acme Media", "work_format": "remote",
         "location": None, "description": "Короткие вертикальные ролики и моушн в штате."}),
}
# Five the strict gate still turns away, and why.
REJECTS = {
    "smm": ("Нужен SMM-специалист вести Instagram салона: 20 постов в месяц, 25 000 ₽.",
            "not_niche"),
    "copy": ("Need a copywriter for 10 blog articles about fintech, $50 each.", "not_niche"),
    "promo": ("Дизайнер логотипов и айдентики, портфолио на Behance, беру заказы от 5000 ₽!",
              "self_promo"),
    "course": ("Курс по монтажу в Premiere Pro с нуля: 30 уроков, скидка 40% до воскресенья!",
               "ad"),
    "unpaid": ("Ищем дизайнера баннеров: сделайте бесплатное тестовое — 3 баннера, лучший "
               "получит заказ.", "no_pay"),
}


def _run(source: str, texts: dict[str, str], answer) -> list[int]:
    """Every text through both stages and on to a card, with `answer` as
    stage 2's model; the order ids the cards went out for."""
    async def create(**kw):
        if kw["messages"][0]["content"] == llm.CLASSIFY_PROMPT:
            return stage_1_answers_all(kw)
        return answered(json.dumps(answer(kw["messages"][1]["content"].split("CANDIDATE:\n")[1])))

    sent: list[int] = []

    async def go():
        drain()
        for key, text in texts.items():
            assert await pipeline.sink(post(source, key, text, f"https://t.me/c/77/{key}"))
        worker = asyncio.create_task(pipeline.run())
        await _settle(lambda: not queued(source))
        await _restart(worker)

    with provider(create), quick_pipeline(), wired(sent):
        asyncio.run(go())
    return sent


def _stored(source: str, key: str) -> dict:
    row = journalled(source, key)
    assert row["outcome"] == "order" and row["order_id"], row
    return json.loads(store.get_order(row["order_id"])["payload"])


def test_five_posts_come_out_with_their_facts():
    """A design order, a video-editing order, a frontend order, a design
    vacancy and a video vacancy, through both stages with a fake model: each
    is stored with the section, the niche and sub-niches, the pay in dollars,
    the currency and the country users will be matched on, and goes out."""
    source = "facts:five"
    by_text = {text: answer for text, answer in POSTS.values()}

    def answer(candidate):
        return {"is_order": True, "reject": None, "stack": [], "red_flags": [],
                **by_text[candidate]}

    sent = _run(source, {k: text for k, (text, _) in POSTS.items()}, answer)
    got = {key: _stored(source, key) for key in POSTS}
    assert sorted(sent) == sorted(journalled(source, k)["order_id"] for k in POSTS), \
        "every one of them is a card that goes out"

    expect = {
        "design": ("order", "a", {"design": ["brand"]}, 165, "RUB", "RU"),
        "video": ("order", "a", {"video": ["editing"]}, 300, "USD", "US"),
        "frontend": ("order", "a", {"dev": ["frontend"]}, 1620, "EUR", "DE"),
        "design_job": ("vacancy", "v", {"design": ["uiux"]}, 1200, "KZT", "KZ"),
        "video_job": ("vacancy", "v", {"video": ["shorts", "motion"]}, 2500, "USD", None),
    }
    for key, (section, tier, niches, usd, currency, country) in expect.items():
        one = got[key]
        assert (one["section"], one["tier"], one["niches"], one["budget_usd"], one["currency"],
                one["country"]) == (section, tier, niches, usd, currency, country), (key, one)
    assert got["video"]["budget_per"] == "month" and got["frontend"]["budget_per"] == "project"
    job = got["design_job"]
    assert (job["company"], job["work_format"], job["location"]) == (
        "Northwind Labs", "hybrid", "Алматы"), job
    assert got["design"]["company"] is None, "an order carries no vacancy's facts"

    card = bot.render(got["design"], ["https://t.me/c/77/design"])
    assert card.split("\n")[1:3] == ["📝 Заказ · 💰 15 000 ₽ (≈ $165)",
                                     "🎨 Дизайн: Логотипы и фирменный стиль"], card
    vacancy = bot.render(got["design_job"], ["https://t.me/c/77/design_job"])
    assert vacancy.startswith("<b>UI/UX-дизайнер в штат</b>\n💼 Вакансия") and \
        "\n🎨 Дизайн: UI/UX" in vacancy, vacancy
    assert "🏛 Northwind Labs · 🔀 гибрид · 📍 Алматы" in vacancy, vacancy
    assert len({icon.split()[0] for icon in texts.WORK_FORMATS.values()}) == 3, \
        "office and hybrid told apart at a glance"
    video = bot.render(got["video"], ["l"])
    assert "💰 $300/month" in video and "≈" not in video, "dollars are not said twice"
    remote = bot.render(got["video_job"], ["l"])
    assert "🎬 Видео: Короткие вертикальные видео, Моушн-дизайн" in remote
    assert "🏛 Acme Media · 🏠 удалённо" in remote


def test_the_strict_gate_still_turns_away_what_no_feed_wants():
    """An SMM order, a copywriting order, a designer advertising themselves, a
    course ad and an unpaid test task: each rejected for its reason, counted
    in /stats under its Russian words, and sent to nobody."""
    source = "facts:rejects"
    by_text = {text: reason for text, reason in REJECTS.values()}

    def answer(candidate):
        return {"is_order": True, "section": "order", "reject": by_text[candidate],
                "evidence": None, "niches": {}, "title": "x", "stack": [], "description": "x"}

    sent = _run(source, {k: text for k, (text, _) in REJECTS.items()}, answer)
    assert sent == [], "no card for any of them"
    for key, (_, reason) in REJECTS.items():
        row = journalled(source, key)
        assert (row["outcome"], row["reason"], row["order_id"]) == ("rejected", reason, None), row
    today = store.day()
    counted = store.stats_between(today, today)[source]
    assert {k: n for k, n in counted.items() if k.startswith("rej:")} == {
        "rej:not_niche": 2, "rej:self_promo": 1, "rej:ad": 1, "rej:no_pay": 1}, counted
    labels = dict(bot._rejects(counted))
    assert labels == {"не наша ниша: не разработка, дизайн или видео": 2,
                      "самопиар, портфолио или резюме": 1, "реклама": 1,
                      "без оплаты: бесплатно, за отзыв, тестовое, доля": 1}, labels


def test_a_niche_the_model_invents_never_reaches_the_stored_order():
    """Only the catalog's keys are stored, whatever else the model wrote next
    to them."""
    source = "facts:invented"
    texts = {"logo": "Нужен логотип для барбершопа «Бритва» и визитки, 7 000 ₽."}

    def answer(candidate):
        return {"is_order": True, "section": "order", "reject": None, "title": candidate[:30],
                "stack": [], "description": candidate, "budget": None,
                "niches": {"copywriting": ["slogans"], "design": ["logos", "brand"],
                           "marketing": []},
                "evidence": "логотип для барбершопа"}

    _run(source, texts, answer)
    assert _stored(source, "logo")["niches"] == {"design": ["brand"]}


def test_a_post_is_never_let_through_without_a_niche():
    """The niche is what every user is matched on, so it is required: an
    answer that lets a post through naming none of the catalog's — the key
    left out, or only keys the catalog does not have — is no answer, and the
    next try is asked. When every try answers so, no order is stored: the post
    is turned away as `no_niche` and counted, rather than set aside and asked
    the same question for a week. A post turned away needs no niche: work
    outside them is `not_niche`."""
    source = "facts:no-niche"
    text = "Нужен человек сделать сайт-визитку для студии йоги «Лотос», 20 000 ₽."
    answers = iter([
        {"niches": {"web": ["sites"]}},
        {},
        {"niches": []},
    ])

    async def create(**kw):
        return answered(json.dumps({
            "is_order": True, "section": "order", "reject": None, "title": "Сайт-визитка",
            "evidence": "сайт-визитку для студии", "budget": "20 000 ₽", **next(answers)}))

    with provider(create):
        asyncio.run(pipeline._handle(post(source, "1", text, "https://t.me/c/77/1")))
    assert next(answers, None) is None, "every try was asked"
    assert store.conn().execute("SELECT COUNT(*) FROM orders WHERE links LIKE ?",
                                ("%t.me/c/77/1%",)).fetchone()[0] == 0, "no order is stored"
    today = store.day()
    assert store.stats_between(today, today)[source] == {"smart": 1, f"rej:{llm.NO_NICHE}": 1}

    async def turned_away(**kw):
        return answered(json.dumps({"is_order": True, "section": "order",
                                    "reject": "not_niche", "evidence": None}))

    with provider(turned_away):
        asyncio.run(pipeline._handle(post(source, "2", "Нужен копирайтер на 10 статей, 5 000 ₽",
                                          "https://t.me/c/77/2")))
    assert store.stats_between(today, today)[source].get("rej:not_niche") == 1


def test_a_dollar_or_pound_sign_another_currency_writes_is_that_currency():
    """«R$» is Brazil's and «E£» Egypt's, not the dollar or the pound their
    signs end in: the countries a user leaves out (users.MARKETS) go by them."""
    assert facts.currency_of("R$ 5 000") == "BRL"
    assert facts.currency_of("E£3000") == "EGP"
    assert facts.currency_of("$500") == "USD" and facts.currency_of("£40/hr") == "GBP"
    assert facts.currency_of("US$ 900") == "USD"
    # Canada's and Australia's, whose countries a user leaves out with them.
    assert facts.currency_of("C$5,000") == "CAD" and facts.currency_of("CA$ 80/hr") == "CAD"
    assert facts.currency_of("A$ 1200") == "AUD" and facts.currency_of("AU$900") == "AUD"
    assert facts.currency_of("5000 канадских долларов") == "CAD"
    assert facts.to_usd(facts.amount_of("C$1000"), "CAD", "project") == 730


def test_a_cyrillic_post_gives_its_country_away():
    """Services, phone codes, sites and letters of one country are its sign;
    the Russian language, a flag and a country left out are none."""
    signs = facts.country_by_signs
    for text in ("Нужен таргетолог, реклама в ВК", "Настроить Яндекс.Директ и Метрику",
                 "Нужен бот, битрикс24 + amoCRM", "Дизайнер карточек для WB и Ozon",
                 "Оплата на Сбер, берём самозанятых", "Маркетолог / Я.Директ",
                 "Звоните: 8 (900) 000-00-00", "Переделать сайт example.ru"):
        assert signs(text) == "RU", text
    for text in ("Шукаю розробника телеграм бота", "Потрібна людина для сайту",
                 "Нужен сайт, бюджет 5000 грн",
                 "Лендинг, отправка Новой почтой, оплата на ФОП", "Пишите: +380 00 000 00 00",
                 "Нужен бот, реклама в ВК, оплата на монобанк"):
        assert signs(text) == "UA", text
    for text in ("Нужен сайт, оплата через ЕРИП", "Таргет в ВК, тел. +375 29 000-00-00",
                 "Шукаем дызайнера ў каманду", "Лендинг за 500 бел. руб"):
        assert signs(text) == "BY", text
    for text in ("Ищу разработчика, который сделает сайт для студии", "Я директор, ищу дизайнера",
                 "Senior C++, удалённо (кроме РФ и РБ)", "Работаем с 🇷🇺 🇺🇦 🇰🇿",
                 "Рaбoтa нa дoму, зaрплатa кaждую нeдeлю, oднa чужaя бyквa і",
                 "Need a VK and Yandex ads expert, see example.ru", "Сборщик заказов, сберегаем время"):
        assert signs(text) is None, text
