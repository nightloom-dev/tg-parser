"""Dedup: fingerprints, the fuzzy match, reposts and the claim ledger.

Run through test_pipeline.py at the repo root.
"""

import asyncio
import itertools
import json
from difflib import SequenceMatcher

from src.tgparser.core import dedup, facts, llm, notify, pipeline, store
from src.tgparser.core.config import cfg
from src.tgparser.core.models import Post
from src.tgparser.delivery import telegram as bot
from src.tgparser.sources.telegram import adapter as reader
from tests.helpers import (
    BOT_ORDER,
    MATCHED,
    NICHED,
    ORDER,
    OTHER,
    REAL,
    SHOP_ORDER,
    gibberish,
    post,
)

# Two chats, as the pipeline now names them.
CHAT = reader.source_key(-1012)


# Same order, reworded the way a repost actually is.
REPOST = dict(ORDER, description="Требуется доработать REST API магазина и написать тесты.")


# Reworded much harder than REPOST — ~0.68 similar, which sits between the two
# bars: it collapses only when the client handle says it is the same person.
REWORD = {"role": "Backend Python", "stack": ["FastAPI", "PostgreSQL", "Python"],
          "description": "Нужен человек на доработку REST API магазина, плюс тесты."}


def _age(order_id: int, seconds: int) -> None:
    """Backdate one order. Scoped to a single row: every check shares the database."""
    conn = store.conn()
    conn.execute(
        "UPDATE orders SET created_at = created_at - ? WHERE id=?", (seconds, order_id)
    )
    conn.commit()


def test_dedup():
    a, b, c = (dedup.normalize(x) for x in (ORDER, REPOST, OTHER))
    assert a and "backend" in a and "фигма" not in a
    oid = store.insert_order(a, dict(ORDER, **NICHED), ["https://t.me/chat1/10"])
    assert dedup.find_duplicate(b) == oid, "reworded repost must collapse into the original"
    assert dedup.find_duplicate(c) is None, "an unrelated order must not collapse"


def test_fingerprint_ignores_cosmetics():
    """What a repost keeps is the words. Everything around them moves."""
    assert dedup.fingerprint(REAL) == dedup.fingerprint(REAL.upper())
    assert dedup.fingerprint(REAL) == dedup.fingerprint(
        "🔥🔥 Нужен телеграм-бот на python\n\nс оплатой через юкассу — бюджет 40к, срок 2 недели!!!"
    ), "emoji, case, line breaks and punctuation are not part of the message"
    assert dedup.fingerprint(REAL) != dedup.fingerprint(REAL + " UP, всё ещё актуально")
    assert dedup.fingerprint("  ...  ") == "", "a message with no words has no fingerprint"


def test_dedup_window_outlives_the_old_half_hour():
    """The reported bug: delete the post, send it again 40 minutes later, and the
    old 30-minute window had already forgotten it."""
    assert cfg.dedup_window >= 3600, "half an hour is not long enough to catch a repost"
    norm, text_hash = dedup.normalize(SHOP_ORDER), dedup.fingerprint("сверстать 5 страниц")
    oid = store.insert_order(norm, dict(SHOP_ORDER, **NICHED), ["https://t.me/c/9/1"], text_hash)
    _age(oid, 2400)

    assert dedup.find_duplicate(norm, text_hash) == oid, "40 minutes on, still the same order"
    assert dedup.find_duplicate(norm) == oid, "and the fuzzy path agrees"

    # Past a day only the same words are still the same order, a chat's daily
    # bump; past the hash window they are fair game again — otherwise a
    # monthly repost of a standing offer could never be picked up a second time.
    _age(oid, cfg.dedup_window)
    assert dedup.find_duplicate(norm) != oid, "the fuzzy pass looks back a day"
    assert dedup.find_duplicate(norm, text_hash) == oid, "the exact words, a week"
    _age(oid, cfg.dedup_hash_window)
    assert dedup.find_duplicate(norm, text_hash) is None


def test_a_post_bumped_every_morning_is_one_card():
    """R03-004: freelance chats are bumped daily, the same words each morning.
    The window was a day to the minute, so a bump a few minutes later than
    the day before was a new order, and every user got the same card again
    each day. The exact hash is one indexed probe however far back it looks,
    and looks back a week: a standing offer reposted monthly is still read
    anew."""
    text = "Нужен лендинг на Tilda для автосервиса, 6 блоков, бюджет 15к. Пишите в лс"
    fields = {"title": "Лендинг на Tilda для автосервиса", "stack": ["Tilda"],
              "description": gibberish(9303, 16)}
    parsed, cards = [], []

    async def parse(context, candidate, about="", title_only=False):
        parsed.append(candidate)
        return dict(fields, **MATCHED, reject=None, is_order=True)

    async def deliver(order_id, payload, links):
        cards.append(order_id)

    saved = llm.parse, notify.deliver
    llm.parse, notify.deliver = parse, deliver
    try:
        for day in range(3):
            if cards:
                # The next morning, a few minutes later than the day before.
                _age(cards[0], cfg.dedup_window + 300)
            asyncio.run(pipeline._handle(Post(
                source=reader.source_key(-1084), external_id=f"bump{day}", text=text,
                url=f"https://t.me/c/1/{900 + day}", author="@autoservice", author_id="501")))
        assert len(cards) == 1 and len(parsed) == 1, "a bump each morning is one card, read once"
        assert len(json.loads(store.get_order(cards[0])["links"])) == 3, "with each bump's link"
        _age(cards[0], cfg.dedup_hash_window)
        assert store.order_by_hash(dedup.fingerprint(text), cfg.dedup_hash_window) is None, \
            "past the hash window it is fair game again"
    finally:
        llm.parse, notify.deliver = saved
        store.conn().executemany("UPDATE orders SET text_hash = NULL, norm = 'x' WHERE id = ?",
                                 [(i,) for i in cards])
        store.conn().commit()


def test_overlap_prefilter_is_what_actually_separates_orders():
    """The prefilter is what makes a day-long window affordable, so it must never
    be the thing that loses a repost."""
    stored = dedup.normalize(ORDER)
    # Same order, rewritten only in case endings — the worst case for matching
    # whole words, and the reason the prefilter compares word stems.
    inflected = dedup.normalize({
        "role": "Backend-разработчика", "stack": ["Python", "FastAPI", "PostgreSQL"],
        "description": "Нужен допил REST API интернет-магазину и покрытие тестов.",
    })
    marks = dedup.shingles(stored)
    assert dedup.overlap(marks, dedup.shingles(inflected)) >= cfg.dedup_overlap
    assert dedup.find_duplicate(inflected) is not None, "inflection is not a new order"

    # And what it buys: SequenceMatcher's own cheap bound compares character
    # counts, which two unrelated Russian texts of similar length always share.
    unrelated = dedup.normalize({
        "role": "DevOps-инженер", "stack": ["Kubernetes", "Terraform"],
        "description": "Перенести кластер в новый регион и настроить мониторинг на Grafana.",
    })
    assert SequenceMatcher(None, stored, unrelated).quick_ratio() > 0.7, \
        "the character bound cannot tell these apart — that is the whole point"
    assert dedup.overlap(marks, dedup.shingles(unrelated)) < cfg.dedup_overlap
    assert dedup.find_duplicate(unrelated) is None


def test_same_client_gets_a_lower_bar():
    """A client reposting their own task rewrites more of it than a copy-paste
    between two chats does, so the same handle buys a lower similarity bar."""
    stored, candidate = dedup.normalize(ORDER), dedup.normalize(REWORD)
    ratio = SequenceMatcher(None, stored, candidate).ratio()
    assert cfg.dedup_ratio_client <= ratio < cfg.dedup_ratio, f"fixture drifted to {ratio:.2f}"

    oid = store.insert_order(
        stored, dict(ORDER, **NICHED), ["https://t.me/c/8/1"], "", dedup.client_key("@ShopOwner")
    )
    assert dedup.find_duplicate(candidate, client="@shopowner") == oid, "same client, one order"
    assert dedup.find_duplicate(candidate, client="@stranger") is None, \
        "a stranger posting something vaguely similar is a different order"
    assert dedup.find_duplicate(candidate) is None, "and so is an order with no client at all"


_posts = itertools.count()


def _said(source: str, text: str, who: str | None = None, by: str | None = None,
          **answer) -> tuple[Post, dict]:
    """A post as its source hands it over, and stage 2's answer for it.

    `who` is the name the platform shows, `by` the id it tells people apart
    by: none for a channel's own post. The answer is in the shape the prompt
    asks for, a title, a stack and two sentences of what to do and what to
    hand over, in Russian whatever the post was written in; the client is
    the one the post names, if any."""
    n = next(_posts)
    post = Post(source=source, external_id=f"fx{n}", text=text,
                url=f"https://example.test/fx/{n}", author=who, author_id=by)
    return post, {"niches": {"design": []}, "section": "order", "client": None, **answer}


def _read(*posts: tuple[Post, dict]) -> list[int]:
    """The posts through the pipeline one after another, stage 2 answering
    each with its own answer: the order each one ends up on, the one it made
    or the one it was folded into."""
    answers = {post.text: answer for post, answer in posts}
    on: list[int] = []

    async def parse(context, candidate, about="", title_only=False):
        answer = answers[candidate]
        tier = "v" if answer["section"] == "vacancy" else "a"
        return dict(answer, **facts.read(answer), tier=tier, reject=None, is_order=True)

    async def deliver(order_id, payload, links):
        on.append(order_id)

    async def reposted(order_id, source):
        on.append(order_id)

    saved = llm.parse, notify.deliver, notify.reposted
    llm.parse, notify.deliver, notify.reposted = parse, deliver, reposted
    try:
        for post, _ in posts:
            asyncio.run(pipeline._handle(post))
    finally:
        llm.parse, notify.deliver, notify.reposted = saved
        # Out of every later check's way.
        store.conn().executemany("UPDATE orders SET text_hash = NULL, norm = 'x' WHERE id = ?",
                                 [(i,) for i in set(on)])
        store.conn().commit()
    return on


TG_A, TG_B = reader.source_key(-1081), reader.source_key(-1082)
CHANNEL = reader.source_key(-1083)
REELS = {"title": "Монтаж Reels для салона", "stack": ["CapCut"], "niches": {"video": []},
         "description": "Смонтировать 5 роликов Reels для салона красоты из готовых исходников."
                        " Сдать готовые видео."}
PY_JOB = {"title": "Python-разработчик", "section": "vacancy", "niches": {"dev": []},
          "description": "Нужен Python-разработчик в команду. Удалённо, полный день."}
SENIOR = {"title": "Senior Python-разработчик", "section": "vacancy", "niches": {"dev": []},
          "stack": ["Python", "Django", "PostgreSQL"]}

# R03-002: two clients asking for the same kind of work on the same day.
# Stage 2 retells every order in one shape, and what tells two orders apart,
# the client, the pay and a vacancy's company, is not in the retelling: each
# pair here reads as one repost, 0.8 to 1.0 alike, over DEDUP_RATIO, and the
# second order used to be folded into the first and reach nobody.
TWO_CLIENTS = [
    # Template-shaped: one retelling but for a word, or not even that.
    (_said(TG_A, "Сделайте лендинг на Tilda для студии йоги, макета нет. Пишите в лс.",
           "@anna", "101", title="Лендинг на Tilda", stack=["Tilda"],
           description="Нужно сделать лендинг на Tilda. Сдать готовый сайт."),
     _said(TG_B, "Нужен лендинг на Тильде под курс по копирайтингу, тексты есть, в лс",
           "@boris", "102", title="Лендинг на Tilda", stack=["Tilda"],
           description="Нужно сделать лендинг на Tilda. Сдать готовый сайт.")),
    (_said(TG_A, "Ищу дизайнера: логотип для нашей кофейни, нужен вектор. Пишите в лс",
           "@kate", "103", title="Логотип для кофейни",
           description="Разработать логотип для кофейни. Сдать исходники в векторе."),
     _said(TG_B, "Нужен логотип для пекарни, исходники в векторе обязательно. ЛС",
           "@ivan", "104", title="Логотип для пекарни",
           description="Разработать логотип для пекарни. Сдать исходники в векторе.")),
    (_said(TG_A, "Нужен дизайн 5 карточек товара для WB, пишите @seller_wb",
           "@seller_wb", "105", client="@seller_wb", title="Дизайн карточек для Wildberries",
           stack=["Figma"],
           description="Сделать дизайн 5 карточек товара для Wildberries. Сдать макеты."),
     _said(TG_B, "Ищу дизайнера инфографики на Ozon, 10 карточек, @ozon_shop",
           "@ozon_shop", "106", client="@ozon_shop", title="Дизайн карточек для Ozon",
           stack=["Figma"],
           description="Сделать дизайн 10 карточек товара для Ozon. Сдать макеты.")),
    (_said("reddit:forhire", "[Hiring] Webflow landing page for our SaaS, DM me",
           "u/saas_founder", "saas_founder", title="Лендинг на Webflow", stack=["Webflow"],
           niches={"dev": []},
           description="Сделать лендинг на Webflow для SaaS-продукта. Сдать опубликованный сайт."),
     _said("reddit:forhire", "[Hiring] Need a Webflow landing for a dental clinic",
           "u/dr_smile", "dr_smile", title="Лендинг на Webflow", stack=["Webflow"],
           niches={"dev": []},
           description="Сделать лендинг на Webflow для стоматологической клиники."
                       " Сдать опубликованный сайт.")),
    (_said(TG_A, "Строительной компании нужен сайт на вордпрессе, пишите",
           "@stroy_max", "107", title="Сайт на WordPress", stack=["WordPress"],
           niches={"dev": []},
           description="Сделать сайт на WordPress для строительной компании. Сдать готовый сайт."),
     _said(TG_B, "Сайт для юридической фирмы на WordPress, под ключ",
           "@lawyer_olga", "108", title="Сайт на WordPress", stack=["WordPress"],
           niches={"dev": []},
           description="Сделать сайт на WordPress для юридической фирмы. Сдать готовый сайт.")),
    # One recruiter, two employers: the same client, so the lower bar, and
    # only the company says these are two jobs.
    (_said(TG_A, "Acme ищет Python-разработчика (Django), удалёнка, фуллтайм. Резюме @hr_kira",
           "@hr_kira", "109", client="@hr_kira", company="Acme", stack=["Python", "Django"],
           **PY_JOB),
     _said(TG_B, "В Globex нужен Python-разработчик на FastAPI, удалённо. Резюме @hr_kira",
           "@hr_kira", "109", client="@hr_kira", company="Globex", stack=["Python", "FastAPI"],
           **PY_JOB)),
    # Freely reworded.
    (_said(TG_A, "Альфа ищет React-разработчика в штат, удалённо",
           "@hr_alfa", "110", company="Альфа", title="Frontend-разработчик React",
           section="vacancy", stack=["React", "TypeScript"], niches={"dev": []},
           description="Компания ищет frontend-разработчика на React в штат."
                       " Удалённая работа, полный день."),
     _said(TG_B, "Бета: фронтенд на React + Redux, удалёнка, полный день",
           "@hr_beta", "111", company="Бета", title="Frontend-разработчик React",
           section="vacancy", stack=["React", "TypeScript", "Redux"], niches={"dev": []},
           description="Компания ищет frontend-разработчика на React в команду."
                       " Удалёнка, полный рабочий день.")),
    (_said(TG_A, "Нужен дизайн приложения доставки еды, 20 экранов в фигме",
           "@lena_food", "112", title="UI/UX дизайнер мобильного приложения", stack=["Figma"],
           description="Нарисовать дизайн мобильного приложения доставки еды в Figma,"
                       " 20 экранов. Сдать макеты и UI-кит."),
     _said(TG_B, "Ищу UI/UX на фитнес-трекер, ~15 экранов",
           "@max_fit", "113", title="UI/UX дизайн мобильного приложения", stack=["Figma"],
           description="Сделать дизайн мобильного приложения для фитнес-трекера в Figma,"
                       " около 15 экранов. Сдать макеты.")),
    (_said(TG_A, "Логотип и фирстиль для кофейни, нужен логобук",
           "@cafe_owner", "114", title="Логотип и фирменный стиль",
           description="Разработать логотип и фирменный стиль для кофейни."
                       " Сдать логобук и исходники."),
     _said(TG_B, "Стоматология ищет дизайнера на логотип и брендбук",
           "@dent_clinic", "115", title="Логотип и фирменный стиль",
           description="Разработать логотип и фирменный стиль для стоматологии."
                       " Сдать брендбук и исходники.")),
    (_said("boards:remotive", "Senior Python Developer\nAcme Inc\nRemote", "Acme Inc",
           "acme inc", company="Acme Inc",
           description="Ищут senior Python-разработчика в бэкенд-команду."
                       " Полная занятость, удалённо.", **SENIOR),
     _said("boards:wwr", "Senior Python Developer\nInitech\nRemote (EU)", "Initech",
           "initech", company="Initech",
           description="Ищут senior Python-разработчика в платформенную команду."
                       " Полная занятость, удалённо, часовой пояс Европы.", **SENIOR)),
    # One studio, two logos: the same client, and only the pay says so.
    (_said(TG_A, "Студии нужен логотип для кофейни, вектор, 5000 ₽. @studio_pixel",
           "@studio_pixel", "116", client="@studio_pixel", title="Логотип для кофейни",
           budget="5000 ₽",
           description="Разработать логотип для кофейни. Сдать исходники в векторе."),
     _said(TG_B, "Студии нужен логотип для пекарни, вектор, 8000 ₽. @studio_pixel",
           "@studio_pixel", "116", client="@studio_pixel", title="Логотип для пекарни",
           budget="8000 ₽",
           description="Разработать логотип для пекарни. Сдать исходники в векторе.")),
]


def test_two_clients_asking_for_the_same_kind_of_work_are_two_cards():
    """R03-002: a fold is for the same order told twice, and the retelling the
    fuzzy pass compares leaves out whose order it is. Two orders that read
    alike are folded only when nothing either names tells them apart: two
    clients, two sums, two employers are two orders, each its own card."""
    for (first, said_first), (second, said_second) in TWO_CLIENTS:
        a, b = (dedup.normalize(x) for x in (said_first, said_second))
        ratio = SequenceMatcher(None, a, b).ratio()
        assert ratio >= cfg.dedup_ratio, f"fixture drifted to {ratio:.2f}: {second.text}"
        on = _read((first, said_first), (second, said_second))
        assert len(on) == 2 and on[0] != on[1], f"folded into one card: {second.text}"


def test_the_same_words_from_two_people_are_two_posts():
    """R03-002, the hash pass: «пишите в лс» names a different person each
    time, so the same words from two authors of one platform are two orders,
    even though the hash folds them before stage 2 sees the second."""
    text = "Ищу монтажёра на рилс, 10 роликов в месяц, пишите в лс"
    reels = dict(REELS, description="Смонтировать 10 роликов Reels в месяц. Сдать готовые видео.")
    on = _read(_said(TG_A, text, "@olga", "201", **reels),
               _said(TG_B, text, "@petr", "202", **reels))
    assert len(on) == 2 and on[0] != on[1], on


# The same order told twice: each must stay one card.
KATE = "Нужно смонтировать 5 рилс для салона красоты, исходники дам. Пишите в лс"
ONE_ORDER = [
    # The same person, the same words, another chat: the hash, before stage 2.
    (_said(TG_A, KATE, "@kate", "401", **REELS), _said(TG_B, KATE, "@kate", "401", **REELS)),
    # A channel copying it word for word: its own post names nobody to tell apart.
    (_said(TG_A, KATE + "!", "@kate", "401", **REELS),
     _said(CHANNEL, KATE + "!", "@zakazy_feed", None, **REELS)),
    # Reworded and bumped the next morning in another chat: the same client.
    (_said(TG_A, KATE + " Срочно", "@kate", "401", **REELS),
     _said(TG_B, "UP! Ещё ищу монтажёра: 5 рилс для салона, исходники есть", "@kate", "401",
           **dict(REELS, title="Монтаж роликов Reels для салона",
                  description="Смонтировать пять Reels для салона красоты, исходники есть."
                              " Сдать готовые видео."))),
    # A channel's copy with the contact as a link: t.me/kate is @kate.
    (_said(TG_A, KATE + " Бюджет обсудим", "@kate", "401", **REELS),
     _said(CHANNEL, "Заказ: монтаж 5 рилс для салона красоты.\nКонтакт: t.me/kate",
           "@zakazy_feed", None, client="t.me/kate",
           **dict(REELS, description="Смонтировать 5 роликов Reels для салона красоты из"
                                     " исходников. Сдать готовые видео."))),
    # The same job on two boards, its employer named a little differently.
    (_said("boards:remotive", "Senior Python Developer\nAcme\nRemote", "Acme", "acme",
           company="Acme", description="Ищут senior Python-разработчика в бэкенд-команду."
                                       " Полная занятость, удалённо.", **SENIOR),
     _said("boards:wwr", "Senior Python Developer (Django)\nAcme Inc.\nRemote", "Acme Inc.",
           "acme inc.", company="Acme Inc.",
           description="Ищут senior Python-разработчика в бэкенд-команду, полная занятость,"
                       " работа удалённо.", **SENIOR)),
    # The budget written two ways is one sum.
    (_said(TG_A, "Логотип для кофейни, бюджет 40к, пишите", "@kate", "401",
           title="Логотип для кофейни", budget="40к", currency="RUB",
           description="Разработать логотип для кофейни. Сдать исходники в векторе."),
     _said(TG_B, "Нужен логотип кофейне, до 40 000 ₽, исходники в векторе", "@kate", "401",
           title="Логотип для кофейни", budget="до 40 000 ₽",
           description="Разработать логотип для кофейни, исходники сдать в векторе.")),
    # Reposted without the budget: a sum only one of the two names tells
    # nothing apart (R15-007).
    (_said(TG_A, "Логотип для барбершопа, бюджет 300$, исходники в векторе, пишите",
           "@kate", "401", title="Логотип для барбершопа", budget="300$", currency="USD",
           description="Разработать логотип для барбершопа. Сдать исходники в векторе."),
     _said(TG_B, "Ещё ищу дизайнера: логотип для барбершопа, исходники в векторе", "@kate",
           "401", title="Логотип для барбершопа",
           description="Разработать логотип для барбершопа. Сдать исходники в векторе.")),
    # The same words on Reddit and on the n8n forum: two platforms' ids are
    # not one person's or two, they cannot be compared at all.
    (_said("reddit:n8n", "Need an n8n flow from Typeform to Notion, $200", "u/kate_dev",
           "kate_dev", title="Сценарий n8n из Typeform в Notion", stack=["n8n"],
           niches={"dev": []}, description="Собрать сценарий n8n, который переносит ответы"
                                           " Typeform в Notion. Сдать рабочий сценарий."),
     _said("mail:n8n", "Need an n8n flow from Typeform to Notion, $200", "kate",
           "community.n8n.io/kate", title="Сценарий n8n из Typeform в Notion", stack=["n8n"],
           niches={"dev": []}, description="Собрать сценарий n8n, который переносит ответы"
                                           " Typeform в Notion. Сдать рабочий сценарий.")),
]


def test_a_repost_is_still_one_card():
    """What dedup is for keeps working: the same order reposted by its
    client, copied by a channel, put up on two boards or two platforms, is
    one card, folded by the hash or by the fuzzy pass."""
    for first, second in ONE_ORDER:
        on = _read(first, second)
        assert len(on) == 2 and on[0] == on[1], f"two cards for one order: {second[0].text}"


def test_append_link():
    oid = store.insert_order("unique fingerprint alpha", dict(ORDER, source="telegram:-1"),
                             ["https://t.me/a/1"])
    assert store.append_link(oid, "https://t.me/b/2") == ["https://t.me/a/1", "https://t.me/b/2"]
    assert store.append_link(oid, "https://t.me/b/2") is None, "same link must not be added twice"
    # Where a repost came from goes on the order, each once, and never the
    # order's own source: the bot matches on every place it came from.
    store.append_link(oid, "https://t.me/a/3", "telegram:-1")
    store.append_link(oid, "https://reddit.com/r/x/4", "reddit:x")
    store.append_link(oid, "https://reddit.com/r/x/5", "reddit:x")
    payload = json.loads(store.get_order(oid)["payload"])
    assert payload == dict(ORDER, source="telegram:-1", also_from=["reddit:x"]), payload


def test_a_repost_is_told_to_the_bot_with_where_it_came_from():
    """Folded by the hash pass or by the fuzzy one, a repost's link and
    source go on the order, and the bot is told (notify.reposted): a user who
    left out where the order came from may keep where the repost did."""
    text = "Нужен телеграм-бот для записи в барбершоп, оплата 300$, срок неделя."
    fields = {"role": "Бот записи в барбершоп", "stack": ["aiogram"],
              "description": gibberish(9202, 16), "client": "@barber"}
    norm, client = dedup.normalize(fields), dedup.client_key("@barber")
    oid = store.insert_order(norm, dict(fields, **MATCHED, source="mail:n8n"),
                             ["https://community.n8n.io/t/9"], dedup.fingerprint(text), client)
    told: list[tuple[int, str]] = []

    async def fake_reposted(order_id, source):
        told.append((order_id, source))

    async def fake_parse(context, candidate, about="", title_only=False):
        return dict(fields, **MATCHED, reject=None, is_order=True)

    saved = llm.parse, notify.reposted
    llm.parse, notify.reposted = fake_parse, fake_reposted
    try:
        asyncio.run(pipeline._handle(post("reddit:n8n", "barber1", text,
                                          "https://reddit.com/r/n8n/barber1", "@barber")))
        asyncio.run(pipeline._handle(post("telegram:-1009", "barber2", "UP! " + text + " Пишите.",
                                          "https://t.me/c/9/2", "@barber")))
    finally:
        llm.parse, notify.reposted = saved
        store.conn().execute("UPDATE orders SET text_hash = NULL, norm = 'x' WHERE id = ?", (oid,))
        store.conn().commit()
    assert told == [(oid, "reddit:n8n"), (oid, "telegram:-1009")], told
    assert json.loads(store.get_order(oid)["payload"])["also_from"] == [
        "reddit:n8n", "telegram:-1009"]


def test_claim_is_atomic():
    assert store.claim("telegram:-1001", "55") is True
    assert store.claim("telegram:-1001", "55") is False, \
        "a message must never be processed twice"
    assert store.claim("telegram:-1001", "56") is True
    # The key carries the source, so two platforms numbering their posts from
    # 1 cannot claim each other's.
    assert store.claim("reddit:forhire", "55") is True


def test_exact_repost_never_reaches_the_expensive_model():
    """Delete the post, send it again an hour later: new id, new link, same words.

    Nothing upstream notices — `seen` is keyed by message id — so the check has
    to be the text itself, and it has to happen before stage 2 is billed again.
    """
    parsed, delivered = [], []

    async def fake_parse(context, candidate, about="", title_only=False):
        parsed.append(candidate)
        return dict(BOT_ORDER, **NICHED, tier="a", reject=None, is_order=True,
                    client="@botclient")

    async def fake_deliver(order_id, payload, links):
        delivered.append(order_id)

    saved = llm.parse, notify.deliver
    llm.parse = fake_parse
    notify.deliver = fake_deliver
    try:
        def seen(msg_id):
            return post(CHAT, str(msg_id), REAL, f"https://t.me/c/1/{msg_id}", "@botclient")

        asyncio.run(pipeline._handle(seen(1)))
        assert len(delivered) == 1, "the first sighting is an order"
        _age(delivered[0], 3600)
        asyncio.run(pipeline._handle(seen(2)))
    finally:
        llm.parse, notify.deliver = saved

    assert len(parsed) == 1, "an hour-old exact repost must not be parsed again"
    assert len(delivered) == 1, "and must not open a second card"
    assert json.loads(store.get_order(delivered[0])["links"]) == \
        ["https://t.me/c/1/1", "https://t.me/c/1/2"], \
        "its link goes on the order, for the cards that go out from now on and /last"
    today = store.day()
    assert store.stats_between(today, today)[CHAT]["dupes"] == 1


def test_a_repost_edits_nobody_s_card():
    """With hundreds of users, an edit of every copy per repost cost more of
    Telegram's limits than the cards: a repost folds into the order, is
    counted, and the cards already out stay as they are."""
    parsed, delivered = [], []
    text = "Нужен бот записи в барбершоп на aiogram, с оплатой картой и напоминаниями."
    chat = reader.source_key(-1071)

    async def fake_parse(context, candidate, about="", title_only=False):
        parsed.append(candidate)
        return dict(BOT_ORDER, **NICHED, role="Разработчик бота записи", stack=["aiogram"],
                    description="Бот записи в барбершоп с оплатой и напоминаниями.",
                    tier="a", reject=None, is_order=True, client="@barber")

    async def fake_deliver(order_id, payload, links):
        delivered.append(order_id)

    class NoEdits:
        async def edit_message_text(self, *a, **kw):
            raise AssertionError("a repost edited a card")

    assert not hasattr(notify, "refresh"), "the hook that edited every copy is gone"
    saved = llm.parse, notify.deliver, bot.bot
    llm.parse, notify.deliver, bot.bot = fake_parse, fake_deliver, NoEdits()
    try:
        asyncio.run(pipeline._handle(post(chat, "1", text, "https://t.me/c/71/1", "@barber")))
        asyncio.run(pipeline._handle(post(chat, "2", text, "https://t.me/c/71/2", "@barber")))
    finally:
        llm.parse, notify.deliver, bot.bot = saved

    assert len(delivered) == 1 and len(parsed) == 1, "one card, one stage-2 bill"
    row = store.get_order(delivered[0])
    links = json.loads(row["links"])
    assert links == ["https://t.me/c/71/1", "https://t.me/c/71/2"], "and /last has both links"
    stored = json.loads(row["payload"])
    assert stored["source"] == chat and "posted_at" in stored, "the card's footer has its where"


def test_a_fuzzy_repost_says_which_order_and_how_close():
    """A reworded repost is folded after stage 2, and the journal keeps what it
    was folded into and the ratio it cleared — the one way to find a fold of
    two different orders."""
    norm = dedup.normalize(dict(ORDER, role="Журнальный бэкенд"))
    oid = store.insert_order(norm, dict(ORDER, **NICHED), ["https://t.me/c/42/1"],
                             client=dedup.client_key("@journalclient"))
    reworded = dedup.normalize(dict(REPOST, role="Журнальный бэкенд"))
    found = dedup.match(reworded, client="@journalclient")
    assert found is not None and found[0] == oid and found[1] == "fuzzy"
    assert cfg.dedup_ratio_client <= found[2] <= 1.0, found
    assert dedup.find_duplicate(reworded, client="@journalclient") == oid, "the old name agrees"
    text_hash = dedup.fingerprint("журнальный тест, хеш")
    store.conn().execute("UPDATE orders SET text_hash = ? WHERE id = ?", (text_hash, oid))
    assert dedup.match("совсем другое", text_hash) == (oid, "hash", 1.0)


def test_a_repost_of_an_order_that_reaches_nobody_gets_a_card_of_its_own():
    """An order stored before niches were — every order of the team's feed,
    the fold targets of the day after the deploy — and one stage 2 named no
    niche for reach nobody. Folded into one, a repost would reach nobody too,
    counted as a dupe and nothing else: neither the hash pass, before stage 2,
    nor the fuzzy pass after it folds into them, and the repost is a card of
    its own. An order with a niche still takes its reposts."""
    text = "Нужен парсер авиабилетов на Playwright с выгрузкой в Postgres, бюджет 700$."
    text_hash = dedup.fingerprint(text)
    fields = {"role": "Парсер авиабилетов", "stack": ["Playwright", "Postgres"],
              "description": gibberish(9101, 16), "client": "@avia"}
    norm, client = dedup.normalize(fields), dedup.client_key("@avia")
    # As the team's feed stored it: a tier and a score, and no niches at all.
    main_era = dict(fields, tier="a", score={"n": 5, "summary": "ядро"}, source=CHAT)
    no_niche = dict(fields, tier="a", section="order", niches={}, source=CHAT)
    made: list[int] = []
    delivered: list[dict] = []

    async def fake_parse(context, candidate, about="", title_only=False):
        return dict(fields, **MATCHED, reject=None, is_order=True)

    async def fake_deliver(order_id, payload, links):
        made.append(order_id)
        delivered.append(payload)

    saved = llm.parse, notify.deliver
    llm.parse, notify.deliver = fake_parse, fake_deliver
    try:
        for n, payload in enumerate((main_era, no_niche)):
            nobody_s = store.insert_order(norm, payload, ["https://t.me/c/12/1"], text_hash,
                                          client)
            made.append(nobody_s)
            assert store.order_by_hash(text_hash, cfg.dedup_window) is None, payload
            assert dedup.match(norm, text_hash, "@avia") is None, "neither by hash"
            assert dedup.match(norm, "", "@avia") is None, "nor by the fuzzy pass"
            asyncio.run(pipeline._handle(post(CHAT, f"avia{n}", text, f"https://t.me/c/12/{n}",
                                              "@avia")))
            assert made[-1] != nobody_s and len(delivered) == n + 1, \
                "the repost is a card of its own"
            assert json.loads(store.get_order(nobody_s)["links"]) == ["https://t.me/c/12/1"], \
                "and no link on the card that reached nobody"
            # Out of the next round's way.
            store.conn().execute("UPDATE orders SET text_hash = NULL, norm = 'x' WHERE id = ?",
                                 (made[-1],))
            store.conn().commit()

        niched = store.insert_order(norm, dict(fields, **NICHED, tier="a"), ["l"], text_hash,
                                    client)
        made.append(niched)
        assert dedup.match(norm, text_hash, "@avia") == (niched, "hash", 1.0)
        assert dedup.match(norm, "", "@avia")[:2] == (niched, "fuzzy")
    finally:
        llm.parse, notify.deliver = saved
        store.conn().executemany("UPDATE orders SET text_hash = NULL, norm = 'x' WHERE id = ?",
                                 [(i,) for i in made])
        store.conn().commit()
