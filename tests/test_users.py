"""Users and their settings: /start and the setup it opens, /settings, /pause,
/resume, /stop, the ban, the old feed's subscribers, and who gets cards.

Most checks go through the real dispatcher with a fake phone: what a person
types and taps, and every screen as the bot leaves it — the filters, the
callback data, the edits in place and the answers to every tap are the parts
that otherwise only break in production.

Run through test_pipeline.py at the repo root.
"""

import asyncio
import dataclasses
import json
import logging
import pathlib
import re
import sqlite3
import tempfile
import time
from datetime import UTC, datetime

from aiogram.exceptions import TelegramForbiddenError
from aiogram.types import CallbackQuery, Message, Update

from src.tgparser.core import facts, match, registry, store, users
from src.tgparser.core import niches as catalog
from src.tgparser.core.config import cfg
from src.tgparser.delivery import account, texts, texts_en
from src.tgparser.delivery import telegram as bot
from tests.helpers import (
    MATCHED,
    Phone,
    card_readers,
    everything,
    flush,
    forget_users,
    nobody,
    other_database,
    patched,
    set_up,
)

# The answers for orders that name no budget and for vacancies that name no
# salary: one of each pair is marked whatever the threshold.
ANSWERS = (texts.NO_BUDGET_SHOW, texts.NO_BUDGET_HIDE, texts.NO_SALARY_SHOW, texts.NO_SALARY_HIDE)


def chosen(phone: Phone) -> list[str]:
    """The labels marked chosen on the current screen — the choices, not the
    answer for orders without a budget or vacancies without a salary, one of
    which is marked either way."""
    answers = {texts.checked(label, True) for label in ANSWERS}
    return [label for label in phone.labels()
            if label.startswith(texts.CHOSEN) and label not in answers]


def no_pay(phone: Phone) -> list[str]:
    """The two answers for orders without a budget — or vacancies without a
    salary — as the screen labels them."""
    return [label for label in phone.labels()
            if label.removeprefix(texts.CHOSEN + " ") in ANSWERS]


def marked(label: str) -> str:
    return texts.checked(label, True)


# --- the setup ---------------------------------------------------------------


def test_a_new_user_goes_through_every_setup_screen_to_done():
    """From /start to «Готово», with «Назад» and «Все направления» on the way:
    three questions, one message, edited in place, every tap answered, and
    what is stored is exactly what was tapped. The filters are no steps of
    it: each is answered by its default and is a button of the summary. The
    first «Готово» starts the trial."""
    with nobody(6101):
        phone = Phone(6101)
        (greeting,) = phone.send("/start")
        assert "бесплатно" in greeting and "минуту" in greeting, "what it costs and takes"
        assert all(n.label[:1].lower() + n.label[1:] in greeting for n in catalog.CATALOG), \
            "and which niches, «3D-графика» as written"
        assert phone.labels() == [texts.START, texts.language_button("ru")] \
            and store.user(6101).set_up is False
        screen = phone.last

        phone.tap(texts.START)
        assert "Шаг 1 из 3" in phone.text() and texts.TITLES["sec"] in phone.text()
        assert phone.tap(texts.NEXT) == texts.NEED_SECTION, "no section, no step forward"
        assert "Шаг 1 из 3" in phone.text(), "and the screen stays where it was"
        phone.tap("📝 Заказы")
        phone.tap("💼 Вакансии")
        assert chosen(phone) == ["✅ Вакансии"], "one section a profile: a tap picks it"
        assert phone.tap("✅ Вакансии") == "" and chosen(phone) == ["✅ Вакансии"], \
            "and the one picked stays picked"
        assert "Шаг 1 из 3" in phone.text(), "and the count does not move under the finger"
        phone.tap(texts.NEXT)

        assert "Шаг 2 из 3" in phone.text() and texts.BACK in phone.labels()
        assert phone.tap(texts.NEXT) == texts.NEED_NICHE, "nor without a niche"
        phone.tap("🎨 Дизайн")
        phone.tap("💻 Разработка")
        assert chosen(phone) == ["✅ Разработка"], "one niche a profile, as the section"
        phone.tap(texts.NEXT)

        assert "Шаг 3 из 3 · 💻 Разработка" in phone.text() and "(1 из" not in phone.text()
        assert chosen(phone) == [f"{texts.CHOSEN} {texts.ALL_SUBS}"], "a niche starts whole"
        phone.tap("Фронтенд")
        phone.tap("Боты")
        assert chosen(phone) == ["✅ Фронтенд", "✅ Боты"], "narrowed, «все» no longer marked"
        phone.tap(texts.ALL_SUBS)
        assert chosen(phone) == [f"{texts.CHOSEN} {texts.ALL_SUBS}"], "«Все» as a shortcut"
        phone.tap("Фронтенд")
        phone.tap(texts.NEXT)
        assert texts.SUMMARY_HEAD in phone.text()
        phone.tap(texts.BACK)
        assert "Шаг 3 из 3 · 💻 Разработка" in phone.text(), "«Назад» goes back a step"
        assert chosen(phone) == ["✅ Фронтенд"], "with what was chosen there"
        phone.tap(texts.NEXT)

        # The summary: what was chosen, and every filter at its default, a
        # button each — nobody is walked through them.
        summary = phone.text()
        assert texts.SUMMARY_HEAD in summary and texts.SUMMARY_FILTERS in summary
        for line in ("💼 Только вакансии", "💻 Разработка: Фронтенд",
                     "💵 Зарплата любая, в том числе не указанная", "🏠 Формат работы: любой",
                     "🌍 Исключённые страны: нет"):
            assert line in summary, (line, summary)
        assert "Дизайн" not in summary and "💰" not in summary
        assert phone.labels() == [texts.DONE,
                                  *(texts.PARTS[k] for k in ("sal", "fmt", "mkt", "reg", "src")),
                                  texts.BACK], "«Готово» first, then the filters"
        assert store.user(6101).set_up is False and not store.user(6101).gets_cards, \
            "nothing is sent before «Готово»"

        phone.tap(texts.PARTS["sal"])
        assert texts.part("От какой зарплаты в месяц?") in phone.text() and "Шаг" not in phone.text()
        assert "за месяц" in phone.text() and "LinkedIn" in phone.text(), \
            "what it is held against, and what hiding the unnamed ones costs"
        assert chosen(phone) == ["✅ Любая"], "any salary until told otherwise"
        assert no_pay(phone) == [marked(texts.NO_SALARY_SHOW), texts.NO_SALARY_HIDE], \
            "both answers, the one in force marked, each naming what it is about"
        phone.tap("$2 000")
        phone.tap(texts.NO_SALARY_HIDE)
        assert chosen(phone) == ["✅ $2 000"]
        assert no_pay(phone) == [texts.NO_SALARY_SHOW, marked(texts.NO_SALARY_HIDE)]
        assert phone.labels()[-1] == texts.PART_TO_SUMMARY and texts.BACK not in phone.labels() \
            and texts.PART_DONE not in phone.labels(), \
            "one way out, and not a «Готово» that reads as the setup's"
        phone.tap(texts.NO_SALARY_SHOW)
        phone.tap(texts.PART_TO_SUMMARY)

        # The work format, as a niche's sub-niches: every one until one is
        # picked, and no tap here can leave none.
        phone.tap(texts.PARTS["fmt"])
        whole = [marked(texts.ALL_FORMATS)]
        assert chosen(phone) == whole, "every format at first"
        assert phone.labels()[1:4] == ["🏠 Удалённо", "🏢 Офис", "🔀 Гибрид"]
        phone.tap("🏠 Удалённо")
        assert chosen(phone) == ["✅ Удалённо"], "the first one picked narrows to it"
        phone.tap("🔀 Гибрид")
        assert chosen(phone) == ["✅ Удалённо", "✅ Гибрид"]
        phone.tap("🏢 Офис")
        assert chosen(phone) == whole, "all three is every format"
        phone.tap("🔀 Гибрид")
        phone.tap("✅ Гибрид")
        assert chosen(phone) == whole, "and so is none of them"
        phone.tap("🏠 Удалённо")
        phone.tap("🔀 Гибрид")
        phone.tap(texts.PART_TO_SUMMARY)

        phone.tap(texts.PARTS["mkt"])
        ru, by = users.market("RU"), users.market("BY")
        assert phone.tap("🇷🇺 Россия (₽)") == texts.market_toast(ru, True) and \
            "не присылаю" in phone.toasts[-1], "a tick that takes away says so"
        phone.tap("🇧🇾 Беларусь (Br)")
        assert phone.tap("🚫 Беларусь (Br)") == texts.market_toast(by, False)
        assert [x for x in phone.labels() if x.startswith(texts.LEFT_OUT)] == ["🚫 Россия (₽)"]
        phone.tap(texts.PART_TO_SUMMARY)
        assert "🛂 Мой регион: не указан" in phone.text(), "nobody asked, nothing kept back"

        phone.tap(texts.PARTS["reg"])
        assert chosen(phone) == [texts.checked(texts.ANY_REGION, True)], "none until told"
        eu = users.region("eu")
        assert phone.tap("🇪🇺 Европа") == texts.region_toast(eu)
        assert chosen(phone) == ["✅ Европа"], "one region, as one threshold"
        phone.tap("🌐 СНГ")
        assert chosen(phone) == ["✅ СНГ"] and store.user(6101).settings.home_region == "cis"
        assert phone.tap(texts.ANY_REGION) == texts.region_toast(None)
        assert store.user(6101).settings.home_region is None
        phone.tap("🇪🇺 Европа")
        phone.tap(texts.PART_TO_SUMMARY)

        summary = phone.text()
        for line in ("💵 Зарплата от $2 000 в месяц или не указана\n",
                     "🏠 Формат работы: удалённо, гибрид\n",
                     "🌍 Исключённые страны: Россия (₽)", "🛂 Мой регион: Европа"):
            assert line in summary, (line, summary)
        assert store.user(6101).plan == users.DEFAULT_PLAN, "no trial before «Готово»"
        phone.tap(texts.DONE)

        assert "Готово, лента включена" in phone.text() and "/settings" in phone.text()
        assert "/me - твоя статистика" in phone.text(), "and where their numbers are"
        assert "Сейчас пришлю" in phone.text(), "and that the last day's cards are coming"
        assert phone.edits and set(phone.edits) == {screen} and len(phone.sent) == 1, \
            "one message, edited in place all the way"
        user = store.user(6101)
        assert user.set_up and user.gets_cards and 6101 in [u.id for u in store.active_users()]
        assert user.settings == users.Settings(
            sections=["vacancy"], niches={"dev": ["frontend"]},
            min_salary_usd=2000, show_no_salary=True, exclude_formats=["office"],
            exclude_countries=["RU"], exclude_currencies=["RUB"], home_region="eu",
        ), user.settings
        assert user.name == "Анна" and user.username == "u6101" and user.joined
        assert user.plan == users.TRIAL_PLAN and user.paid_until is not None
        assert abs(user.paid_until - time.time() - users.TRIAL_DAYS * users.DAY) < 60, \
            "the trial runs from the first «Готово»"
        said = {"", texts.NEED_SECTION, texts.NEED_NICHE, texts.market_toast(ru, True),
                texts.market_toast(by, True), texts.market_toast(by, False),
                *(texts.region_toast(users.region(r)) for r in (None, "eu", "cis"))}
        assert set(phone.toasts) <= said, phone.toasts


def test_the_trial_is_called_one_with_its_days_and_what_comes_after():
    """Where a user first meets the trial - the greeting, then «Готово» - it
    is called a trial, with how long it lasts and what comes after it: Free
    and its limits, and what Plus costs. A plan that is no trial is named as
    it is."""
    from src.tgparser.delivery import texts_en

    price = f"${users.PRICES[(users.TRIAL_PLAN, 1)]}"
    for t, words in ((texts, ("пробный", "Free", "до 3 карточек в день", price)),
                     (texts_en, ("trial", "Free", "up to 3 cards a day", price))):
        greeting = t.greeting()
        assert f" {users.TRIAL_DAYS} " in greeting, greeting
        for word in words:
            assert word in greeting, (word, greeting)
    with nobody(6103):
        store.join(6103, "Новый")
        store.save_settings(6103, everything())
        assert store.finish_setup(6103, users.TRIAL_PLAN, users.TRIAL_DAYS)
        user = store.user(6103)
        ru, en = texts.done_text(user), texts_en.done_text(user)
        assert "Пробный" in ru and texts._day(user.paid_until) in ru and "Free" in ru \
            and "Платить ничего не нужно" in ru and "/tariff" in ru, ru
        assert "trial" in en and texts_en._day(user.paid_until) in en and "Free" in en \
            and "don't need to pay" in en and "/tariff" in en, en
        store.set_plan(6103, "pro")
        given = store.user(6103)
        assert texts.done_text(given).endswith(texts.plan_line(given)), "no trial, no trial line"


def test_pro_is_every_person_s_until_the_promo_ends_and_the_plans_tap_says_so():
    """Until users.PROMO_UNTIL a person on a plan below Pro has what Pro
    allows, and «Тарифы» says so in a toast; the plan they hold, what each
    plan is sold as, a group's plan and a person on Pro already are as they
    were, and past it nothing is left of it."""
    pro = users.PLANS[users.PROMO_PLAN]
    with nobody(6104, 6105), patched(users, "PROMO_UNTIL", time.time() + 3600):
        set_up(6104)
        set_up(6105)
        store.set_plan(6104, users.DEFAULT_PLAN)
        free, paid = store.user(6104), store.user(6105)
        assert free.plan == users.DEFAULT_PLAN and free.allows == pro, free.allows
        assert users.allows(users.DEFAULT_PLAN) != pro, "the plans are sold as they are"
        assert account.go(free, account.EDIT, "plan")[2] == texts.PROMO
        assert account.go(free, account.EDIT, "menu")[2] == "", "only the plans say it"
        with patched(account, "TOAST_SECONDS", 0):
            typed = Phone(6104)
            assert texts.PROMO in typed.send("/tariff"), "a typed /tariff says it too"
            assert texts.PROMO not in [text for text, _ in typed.screens.values()], \
                "and the line goes by itself"
            assert texts.PROMO not in Phone(6105).send("/tariff"), "on Pro already: not said"
        assert paid.allows == pro and not paid.promoted
        assert account.go(paid, account.EDIT, "plan")[2] == "", "on Pro already: no toast"
        team = dataclasses.replace(free, plan="team", group=-100)
        assert not team.promoted and team.allows == users.allows("team")
        with patched(users, "PROMO_UNTIL", time.time() - 1):
            assert not free.promoted and free.allows == users.allows(users.DEFAULT_PLAN)
            assert account.go(free, account.EDIT, "plan")[2] == ""
    assert "—" not in texts.PROMO and "—" not in texts_en.PROMO


def test_a_filter_opened_from_the_summary_comes_back_to_it():
    """The summary offers each filter as a button; one changed there comes
    back to the summary, which still waits for «Готово» — and a button of an
    older setup, where a filter was a step, opens it the same way."""
    with nobody(6102):
        store.join(6102, "Борис")
        store.save_settings(6102, users.Settings(sections=["order"], niches={"design": users.ALL}))
        phone = Phone(6102)
        phone.press("u:w:go:sum")
        assert texts.SUMMARY_HEAD in phone.text()
        assert phone.labels() == [texts.DONE,
                                  *(texts.PARTS[k] for k in ("bud", "mkt", "reg", "src")),
                                  texts.BACK]
        phone.tap(texts.PARTS["bud"])
        phone.tap("$50")
        assert phone.labels()[-1] == texts.PART_TO_SUMMARY and texts.BACK not in phone.labels(), \
            "a part of one screen has one way out, back to the summary"
        phone.tap(texts.PART_TO_SUMMARY)
        assert texts.SUMMARY_HEAD in phone.text() and "Бюджет от $50" in phone.text()
        phone.tap(texts.BACK)
        assert "Шаг 3 из 3 · 🎨 Дизайн" in phone.text(), "«Назад» is the last question, not a filter"
        phone.tap(texts.NEXT)
        assert texts.SUMMARY_HEAD in phone.text()

        phone.press("u:w:go:mkt")
        assert texts.part(texts.TITLES["mkt"]) in phone.text() and "Шаг" not in phone.text()
        assert phone.labels()[-1] == texts.PART_TO_SUMMARY
        assert phone.press("u:w:bud:100") == "" and texts.part(texts.TITLES["bud"]) in phone.text()
        assert phone.labels()[-1] == texts.PART_TO_SUMMARY, "an old step's tap is a part's"
        phone.tap(texts.PART_TO_SUMMARY)
        phone.tap(texts.DONE)
        assert store.user(6102).set_up and store.user(6102).settings.min_budget_usd == 100



def test_only_vacancies_have_no_budget():
    """The budget is about orders: with vacancies alone the summary neither
    says nor offers it, and the menu has no such part. The setup is three
    questions whatever is chosen."""
    with nobody(6103):
        phone = Phone(6103)
        phone.send("/start")
        phone.tap(texts.START)
        phone.tap("💼 Вакансии")
        assert "Шаг 1 из 3" in phone.text()
        phone.tap(texts.NEXT)
        phone.tap("🎨 Дизайн")
        phone.tap(texts.NEXT)
        assert "Шаг 3 из 3 · 🎨 Дизайн" in phone.text()
        phone.tap(texts.NEXT)
        assert texts.SUMMARY_HEAD in phone.text() and "💰" not in phone.text(), \
            "the summary has no budget line"
        assert "💵 Зарплата любая, в том числе не указанная" in phone.text()
        assert "🏠 Формат работы: любой" in phone.text()
        assert phone.labels() == [texts.DONE,
                                  *(texts.PARTS[k] for k in ("sal", "fmt", "mkt", "reg", "src")),
                                  texts.BACK]
        phone.tap(texts.DONE)
        phone.send("/settings")
        assert texts.PARTS["bud"] not in phone.labels(), "nor has the menu a budget part"
        assert phone.labels()[:5] == [texts.PARTS[k] for k in ("sec", "nic", "sal", "fmt", "mkt")]



def test_only_orders_have_no_salary_and_no_format():
    """The salary and the work format are about vacancies: with orders alone
    neither is shown in the summary or offered in the menu, while the budget
    is — and a section changed later says which parts of the menu came and
    went."""
    with nobody(6104):
        phone = Phone(6104)
        phone.send("/start")
        phone.tap(texts.START)
        phone.tap("📝 Заказы")
        phone.tap(texts.NEXT)
        phone.tap("🎨 Дизайн")
        phone.tap(texts.NEXT)
        phone.tap(texts.NEXT)
        assert texts.SUMMARY_HEAD in phone.text()
        assert "💵" not in phone.text() and "Формат" not in phone.text()
        assert "💰 Бюджет любой, в том числе не указанный" in phone.text()
        assert phone.labels() == [texts.DONE,
                                  *(texts.PARTS[k] for k in ("bud", "mkt", "reg", "src")),
                                  texts.BACK]

        phone.tap(texts.PARTS["bud"])
        assert texts.part(texts.TITLES["bud"]) in phone.text() and "Шаг" not in phone.text()
        assert "$20/час = $3 200" in phone.text(), "a rate is held as a month of it, and said"
        assert chosen(phone) == ["✅ Любой"], "any budget until told otherwise"
        phone.tap("$300")
        assert "А если бюджет не указан - присылать?" in phone.text()
        assert no_pay(phone) == [marked(texts.NO_BUDGET_SHOW), texts.NO_BUDGET_HIDE], \
            "both answers, the one in force marked, each naming what it is about"
        phone.tap(texts.NO_BUDGET_HIDE)
        assert chosen(phone) == ["✅ $300"]
        assert no_pay(phone) == [texts.NO_BUDGET_SHOW, marked(texts.NO_BUDGET_HIDE)]
        assert phone.tap(marked(texts.NO_BUDGET_HIDE)) == "" and \
            not store.user(6104).settings.show_no_budget, "the marked one again changes nothing"
        assert phone.labels()[-1] == texts.PART_TO_SUMMARY and texts.BACK not in phone.labels()
        phone.tap(texts.PART_TO_SUMMARY)
        assert "💰 Бюджет от $300, только если указан\n" in phone.text(), \
            "what becomes of an order that names none is said either way"
        phone.tap(texts.DONE)
        phone.send("/settings")
        assert phone.labels()[:4] == [texts.PARTS[k] for k in ("sec", "nic", "bud", "mkt")]
        # Vacancies instead: their parts come, the budget goes, and said so.
        phone.tap(texts.PARTS["sec"])
        moved = phone.tap("💼 Вакансии")
        assert moved == texts.section_toast("vacancy", ["sal", "fmt"], ["bud"])
        assert texts.PARTS["sal"] in moved and texts.PARTS["bud"] in moved, moved
        assert chosen(phone) == ["✅ Вакансии"]
        phone.tap(texts.PART_DONE)
        assert {texts.PARTS["sal"], texts.PARTS["fmt"]} <= set(phone.labels())
        assert texts.PARTS["bud"] not in phone.labels()
        assert "💵 Зарплата любая, в том числе не указанная" in phone.text()
        assert store.user(6104).settings.min_budget_usd == 300, \
            "the budget is kept for the day orders come back"
        assert texts.section_toast("order", [], []) == "", "nothing moved, nothing said"


# --- /settings ---------------------------------------------------------------

def test_every_part_of_settings_changes_only_that_part():
    start = users.Settings(sections=["order"], niches={"dev": ["backend"]},
                           min_budget_usd=100, show_no_budget=True,
                           min_salary_usd=1000, show_no_salary=True, exclude_formats=["hybrid"],
                           exclude_countries=["UA"], exclude_currencies=["UAH"])
    with nobody(6110):
        set_up(6110, users.Settings.from_json(start.to_json()))
        phone = Phone(6110)

        def after(part: str, *taps: str) -> users.Settings:
            phone.send("/settings")
            assert texts.MENU_HEAD in phone.text() and texts.STATUS_ON in phone.text()
            phone.tap(texts.PARTS[part])
            for label in taps:
                phone.tap(label)
            assert texts.MENU_HEAD in phone.text(), "and the part leads back to the menu"
            return store.user(6110).settings

        def same_but(now: users.Settings, **changed) -> None:
            want = users.Settings.from_json(start.to_json())
            for key, value in changed.items():
                setattr(want, key, value)
            assert now == want, (now, want)

        same_but(after("bud", "$1 000", texts.NO_BUDGET_HIDE, texts.PART_DONE),
                 min_budget_usd=1000, show_no_budget=False)
        phone.send("/settings")
        phone.tap(texts.PARTS["bud"])
        phone.tap("$100")
        phone.tap(texts.NO_BUDGET_SHOW)
        phone.tap(texts.PART_DONE)

        same_but(after("sec", "💼 Вакансии", texts.PART_DONE), sections=["vacancy"])
        assert phone.toasts[-2:] == [texts.section_toast("vacancy", ["sal", "fmt"], ["bud"]), ""]
        start.sections = ["vacancy"]
        phone.send("/settings")
        phone.tap(texts.PARTS["sec"])
        assert phone.tap("✅ Вакансии") == "" and chosen(phone) == ["✅ Вакансии"], \
            "the section picked stays picked"
        phone.tap(texts.PART_DONE)

        same_but(after("nic", "🎨 Дизайн", texts.TO_SUBS, "Презентации", texts.PART_DONE),
                 niches={"design": ["presentations"]})
        assert phone.toasts[-4] == texts.niche_off_toast(catalog.NICHES["dev"]), \
            "a niche replaced takes its narrowed sub-niches with it, and says so"
        phone.send("/settings")
        phone.tap(texts.PARTS["nic"])
        assert phone.tap("✅ Дизайн") == "" and chosen(phone) == ["✅ Дизайн"], \
            "the niche picked stays picked"
        phone.tap("💻 Разработка")
        assert phone.labels()[-2:] == [texts.PART_DONE, texts.TO_SUBS], \
            "«Готово» on the first screen of the part too, and the way on named"
        phone.tap(texts.TO_SUBS)
        phone.tap("Бэкенд")
        assert phone.labels()[-2:] == [texts.BACK, texts.PART_DONE], \
            "and on the screen after it: nobody walks the niches to get out"
        phone.tap(texts.PART_DONE)
        same_but(store.user(6110).settings)

        same_but(after("sal", "$3 000", texts.NO_SALARY_HIDE, texts.PART_DONE),
                 min_salary_usd=3000, show_no_salary=False)
        assert "💵 Зарплата от $3 000 в месяц, только если указана\n" in phone.text(), \
            "the menu's summary says so"
        phone.send("/settings")
        phone.tap(texts.PARTS["sal"])
        phone.tap("$1 000")
        phone.tap(texts.NO_SALARY_SHOW)
        phone.tap(texts.PART_DONE)

        same_but(after("fmt", "✅ Офис", "🔀 Гибрид", texts.PART_DONE), exclude_formats=["office"])
        assert "🏠 Формат работы: удалённо, гибрид" in phone.text()
        phone.send("/settings")
        phone.tap(texts.PARTS["fmt"])
        phone.tap("✅ Гибрид")
        phone.tap("🏢 Офис")
        assert phone.labels()[-1] == texts.PART_DONE and texts.BACK not in phone.labels()
        phone.tap(texts.PART_DONE)

        same_but(after("mkt", "🇰🇿 Казахстан (₸)", "🚫 Украина (₴)", texts.PART_DONE),
                 exclude_countries=["KZ"], exclude_currencies=["KZT"])
        same_but(after("src", "👽 Reddit", "🟦 LinkedIn", "🚫 LinkedIn", texts.PART_DONE),
                 exclude_countries=["KZ"], exclude_currencies=["KZT"],
                 exclude_places=["reddit"])
        assert "📡 Исключённые источники: Reddit" in phone.text(), "the menu's summary says so"
        assert phone.toasts[-4:-1] == [texts.place_toast("reddit", True),
                                       texts.place_toast(texts.LINKEDIN, True),
                                       texts.place_toast(texts.LINKEDIN, False)]
        assert "больше не присылаю" in phone.toasts[-4], "a tick that takes away says so"
        # Two places read: the one still wanted stays.
        with patched(account, "places", lambda: ["telegram", "reddit"]):
            phone.send("/settings")
            phone.tap(texts.PARTS["src"])
            assert phone.labels()[:2] == ["💬 Telegram", "🚫 Reddit"], \
                "only the places this host reads"
            assert phone.tap("💬 Telegram") == texts.LAST_PLACE
            assert store.user(6110).settings.exclude_places == ["reddit"]
            phone.tap(texts.PART_DONE)
        # One place read: nothing to choose, so no part for it.
        with patched(account, "places", lambda: ["telegram"]):
            phone.send("/settings")
            assert texts.PARTS["src"] not in phone.labels() and "📡" not in phone.text()
        assert store.user(6110).gets_cards, "and nothing of it stopped the cards"


# --- pause, resume, stop, start ----------------------------------------------

def test_the_copy_says_what_it_means_in_both_languages():
    """R09's wording: «Беру» on a group's card that may be a vacancy says
    «карточка», not «заказ»; nothing found is not «ещё»; Team's screen names
    its button once; step 1 asks before it names profiles; and the English
    that read translated reads as English."""
    from src.tgparser.delivery import texts_en

    for text in (texts.TAKE_ON, texts.TAKE_MINE, texts.take_held("Анна"), texts.GROUP_BOUND,
                 texts.order_gone(7, texts.TAKE_GONE)):
        assert "Заказ" not in text and "взять заказ" not in text and " его " not in text, text
    assert "взять заказ" not in texts.help_html([], ["x"])
    for text in (texts_en.TAKE_ON, texts_en.TAKE_MINE, texts_en.take_held("Anna")):
        assert "gig" not in text, text
    assert "takes the gig" not in texts_en.GROUP_BOUND
    assert "take the gig" not in texts_en.help_html([], ["x"])
    assert "Ещё" not in texts.sample_none(4) and "4 карточки скрыли" in texts.sample_none(4)
    for t in (texts, texts_en):
        assert t.team_screen(False).count(t.TAKE_BUTTON) == 1, t.team_screen(False)
    assert texts.sections_body().endswith("на тарифе Plus.") and "Выбери одно" in \
        texts.sections_body() and "профиль" not in texts.sections_body()
    assert "Pick one" in texts_en.sections_body() and "profile" not in texts_en.sections_body()
    assert texts_en.sections_body().endswith("on the Plus plan.")
    free, plus = (users.User(id=1, plan=p) for p in ("free", "plus"))
    assert texts.more_profiles(free).endswith("1 профиль. До 2 - на Plus, до 5 - на Pro.") \
        and texts.more_profiles(plus).endswith("2 профиля. До 5 - на Pro."), texts.more_profiles(free)
    assert texts_en.more_profiles(free).endswith("1 profile. Up to 2 on Plus, up to 5 on Pro.")
    assert [texts.plan_gives(p).split(",")[0] for p in ("free", "plus", "pro", "team")] == \
        ["1 профиль", "до 2 профилей", "до 5 профилей", "до 7 профилей"]
    for text in (texts_en.STOPPED, texts_en.ALREADY_STOPPED, texts_en.STOPPED_NEW,
                 texts_en.ALREADY_STOPPED_NEW, texts_en.NOT_SET_UP):
        assert "sending nothing" not in text and "send /" in text, text
    assert texts_en.BANNED == "Your access to this bot has been blocked."
    assert "rare news" not in texts_en.PAUSED and "Released" in texts_en.TAKE_OFF
    assert "Only the title came through" in texts_en.TITLE_ONLY
    plans = texts_en.plans_screen(users.User(id=1), True)
    assert "the sum" not in plans and "stays as it is" not in plans, plans


def test_an_empty_first_sample_advises_what_any_plan_can_do():
    """The day before setup had nothing: the advice is what a user on one
    profile can do - loosen the filters, pick other areas - not «add niches»,
    which takes a second profile and so Pro."""
    from src.tgparser.delivery import texts_en

    ru, en = texts.sample_none(0), texts_en.sample_none(0)
    assert "добавь ниши" not in ru and "смягчи фильтры" in ru and "/settings" in ru, ru
    assert "Add niches" not in en and "loosen the filters" in en and "/settings" in en, en


def test_the_newer_texts_draw_what_they_name_from_the_code():
    """R16-008: /forget's preview names the trial plan from users.TRIAL_PLAN,
    as every other text does; /help says a group's plan is priced per group,
    as /tariff does; and a refund that failed is not told to the payer as a
    payment the provider held or returned."""
    from collections import defaultdict

    with patched(users, "TRIAL_PLAN", "pro"):
        preview = texts.forget_preview(None, 42, defaultdict(int, user=1, banned=1))
    assert f"с пробным {texts.plan_name('pro')}" in preview, preview

    per_group = [p for p in users.PLANS if users.allows(p).group and (p, 1) in users.PRICES]
    assert per_group, "a group's plan with a price"
    for t, words in ((texts, "в месяц за группу"), (texts_en, "a month per group")):
        said = t.help_html([], ["x"])
        assert said.count(words) == len(per_group), said
        for p in per_group:
            assert f"${users.PRICES[(p, 1)]} {words}" in said, (p, said)

    for t, words in ((texts, "возврат не прошёл"), (texts_en, "the refund failed")):
        failed = t.payment_trouble_notice(7, 10, "refund_fail")
        assert words in failed and failed != t.payment_trouble_notice(7, 10, "locked"), failed


def test_a_term_named_in_months_says_how_many_days_it_is():
    """R14-009: a term is named in months and counted in days (users.TERMS),
    so «1 месяц» bought on 1 March ends on 31 March. Every screen a term is
    picked on says it before anything is paid, in both languages."""
    group = users.User(id=-100_495_001, name="Студия", plan="team")
    for t, month, year in ((texts, f"Месяц - {users.TERMS[1]} дней",
                            f"12 месяцев - {users.TERMS[12]} дней"),
                           (texts_en, f"A month is {users.TERMS[1]} days",
                            f"12 months are {users.TERMS[12]} days")):
        for screen in (*(t.terms_screen(p) for p, _ in users.PRICES if not users.allows(p).group),
                       t.team_screen(False), t.team_screen(True), t.group_plans_screen(group)):
            assert month in screen and year in screen, screen


def test_pause_and_stop_on_a_plan_with_an_end_say_its_days_still_run():
    """A paid plan's days are not frozen by /pause or /stop, and a payer who
    stops the feed is not told when it ends either: the answer says until
    when it runs. A plan with no end date has nothing to add."""
    from src.tgparser.delivery import texts_en

    with nobody(6125):
        set_up(6125)
        phone = Phone(6125)
        assert phone.send("/pause") == [texts.PAUSED], "no end date, nothing to say"
        phone.send("/resume")
        until = int(time.time()) + 10 * users.DAY
        store.set_plan(6125, "plus", until)
        user = store.user(6125)
        line = texts.plan_runs(user)
        assert "Plus" in line and texts._day(until) in line and "не замораживаются" in line, line
        assert phone.send("/pause") == [texts.PAUSED + line]
        phone.send("/resume")
        assert phone.send("/stop") == [texts.STOPPED + line]
        en = texts_en.plan_runs(user)
        assert "Plus" in en and texts_en._day(until) in en and "keeps running" in en, en
        store.set_plan(6125, "free")
        assert texts.plan_runs(store.user(6125)) == "", "Free never ends"


def test_pause_resume_stop_and_start_again_survive_a_restart():
    with tempfile.TemporaryDirectory() as tmp, other_database(f"{tmp}/users.db"):
        def restart() -> None:
            store.connect()

        def state() -> tuple[bool, bool, bool]:
            user = store.user(6120)
            return user.paused, user.stopped, user.gets_cards

        phone = Phone(6120)
        assert phone.send("/pause") == [texts.NOT_SET_UP], "nothing to pause before setup"
        assert phone.labels() == [texts.START], "and the way to set up is under it"
        assert store.user(6120) is None, "a command alone makes nobody a user"
        assert phone.send("/stop") == [texts.ALREADY_STOPPED_NEW]
        set_up(6120)

        assert phone.send("/pause") == [texts.PAUSED]
        assert "карточки не приходят" in texts.PAUSED and "/stop" in texts.PAUSED, \
            "what a pause holds, and what it does not"
        assert phone.labels() == [texts.RESUME, texts.SETTINGS], "the way back is under it"
        restart()
        assert state() == (True, False, False) and store.active_users() == []
        assert phone.send("/pause") == [texts.ALREADY_PAUSED]
        assert phone.send("/resume") == [texts.RESUMED]
        assert phone.labels() == [texts.SETTINGS]
        restart()
        assert state() == (False, False, True)
        assert phone.send("/resume") == [texts.ALREADY_ON]

        phone.send("/settings")
        menu = phone.last
        assert texts.STATUS_ON in phone.text()
        assert phone.labels()[-4:] == [texts.STATS, texts.SUPPORT, texts.language_button("ru"),
                                       texts.PAUSE], "the switch is the last row"
        assert phone.tap(texts.PAUSE) == texts.PAUSED_TOAST
        assert texts.STATUS_PAUSED in phone.text() and "<b>" in texts.STATUS_PAUSED
        assert phone.labels()[-4:] == [texts.STATS, texts.SUPPORT, texts.language_button("ru"),
                                       texts.RESUME], "in the same place either way"
        restart()
        assert state() == (True, False, False)
        assert phone.tap(texts.RESUME, menu) == texts.RESUMED_TOAST, \
            "the menu drawn before the restart still works"
        assert state() == (False, False, True)

        kept = store.user(6120).settings
        assert phone.send("/stop") == [texts.STOPPED]
        assert "Хорошо" in texts.STOPPED and "/resume" in texts.STOPPED
        assert "новост" in texts.STOPPED and "новост" in dict(texts.COMMANDS)["stop"], \
            "the answer and the menu tell /stop from /pause"
        assert phone.labels() == [texts.RESUME, texts.SETTINGS]
        restart()
        assert state() == (False, True, False) and store.user(6120).settings == kept, \
            "stopped, with the settings kept"
        assert phone.send("/stop") == [texts.ALREADY_STOPPED]
        # A stop is the stronger of the two: nothing is paused under it, and
        # every screen says «остановлена», never «на паузе».
        assert phone.send("/pause") == [texts.PAUSE_WHEN_STOPPED]
        assert phone.tap(texts.PAUSE, menu) == texts.STOPPED_TOAST
        assert state() == (False, True, False), "neither set a pause"
        assert texts.STATUS_STOPPED in phone.text(menu) and \
            phone.labels(menu)[-1] == texts.RESUME
        assert phone.send("/resume") == [texts.RESUMED], "/resume undoes /stop too"
        phone.send("/stop")

        (back,) = phone.send("/start")
        assert back.startswith(texts.WELCOME_BACK) and texts.MENU_HEAD in back
        assert "Лента снова включена" in texts.WELCOME_BACK
        assert "Разработка: все направления" in back, "their summary"
        assert {texts.PARTS["sec"], texts.PAUSE} <= set(phone.labels()), "and the menu"
        restart()
        assert state() == (False, False, True) and store.user(6120).settings == kept

        # Paused and then stopped: /start brings them back still paused, and
        # the menu says so and offers to resume.
        phone.send("/pause")
        phone.send("/stop")
        (back,) = phone.send("/start")
        assert texts.STATUS_PAUSED in back and texts.RESUME in phone.labels()
        assert back.startswith(texts.WELCOME_BACK_PAUSED) and "снова включена" not in back, \
            "and is not told the feed is on"
        assert "на паузе" in texts.WELCOME_BACK_PAUSED and texts.RESUME in texts.WELCOME_BACK_PAUSED, \
            "but that it is paused, and which button ends that"
        phone.send("/stop")
        assert phone.send("/resume") == [texts.RESUMED]

        # Every one of those, counted on its day for the owner's report: a
        # /resume that undid a pause and a stop at once is one return.
        today = store.day()
        assert store.user_stats(today, today) == {
            "user:paused": 3, "user:stopped": 4, "user:resumed": 6}


def test_user_commands_belong_in_a_dm():
    with nobody(6121):
        group = Phone(6121, chat_type="supergroup")
        for command in ("/pause", "/resume", "/stop", "/me", "/tariff"):
            assert group.send(command) == [texts.DM_ONLY], command
        # A group with no feed is told how one is connected — in the DM.
        for command in ("/start", "/settings"):
            assert group.send(command) == [texts.GROUP_HOW], command
        assert store.user(6121) is None, "a group makes nobody a user"
        (help_,) = group.send("/help")
        assert "Что я умею" in help_, "/help answers anywhere"



def test_free_text_and_a_mistyped_command_get_told_where_things_are():
    with nobody(6122, 6123, 6124):
        # Not set up yet: the greeting and the setup it opens, as /start gives.
        newcomer = Phone(6122)
        greeting, _ = account.render(store.join(6122, "Анна"), account.WIZARD, "hi")
        for said in ("привет", "/settigns"):
            assert newcomer.send(said) == [greeting], said
            assert newcomer.labels() == [texts.START, texts.language_button("ru")], said

        # Left the setup before «Готово»: whatever they write brings its
        # summary, with what they chose — not the greeting again.
        store.join(6124, "Вера")
        store.save_settings(6124, users.Settings(sections=["order"], niches={"dev": users.ALL}))
        returning = Phone(6124)
        for said in ("привет", "/start", "/settings"):
            (answer,) = returning.send(said)
            assert answer.startswith(texts.RESUME_SETUP) and texts.SUMMARY_HEAD in answer, said
            assert "💻 Разработка: все направления" in answer, said
            assert returning.labels()[0] == texts.DONE, said
        assert returning.send("/me") == [texts.NOT_SET_UP]
        returning.tap(texts.START)
        assert texts.SUMMARY_HEAD in returning.text(), "the button leads to where they stopped"

        # Set up: where the buttons and the commands are, with the buttons —
        # and the commands themselves still answer, the catch-all being last.
        set_up(6123)
        user = Phone(6123)
        for said in ("привет", "как настроить бюджет?"):
            assert user.send(said) == [texts.unknown()], said
            assert user.labels() == [texts.SETTINGS, texts.STATS], "never a dead end"
        assert user.send("/settigns") == [texts.unknown(command=True)]
        assert "команды" in texts.unknown(command=True) and "/help" in texts.unknown()

        # «Почему ничего не приходит?» is what a paused user writes: the
        # state comes first, and the switch is the first button.
        store.set_flag(6123, "paused", True)
        (answer,) = user.send("почему ничего не приходит?")
        assert answer.startswith(texts.STATUS_PAUSED) and user.labels()[0] == texts.RESUME
        store.set_flag(6123, "stopped", True)
        (answer,) = user.send("ау")
        assert answer.startswith(texts.STATUS_STOPPED) and "на паузе" not in answer
        assert user.tap(texts.RESUME) == texts.RESUMED_TOAST and store.user(6123).gets_cards
        assert texts.STATUS_ON in user.text(), "the answer becomes the menu, the feed on"

        assert user.send("/pause") == [texts.PAUSED]
        assert "Что я умею" in user.send("/help")[0]
        menu, _ = account.render(store.user(6123), account.EDIT, "menu")
        assert user.send("/settings") == [menu], "a command is never taken for free text"

        # In a group the bot is not the one spoken to.
        assert Phone(6123, chat_type="supergroup").send("привет") == []


# --- the ban -----------------------------------------------------------------

def test_a_banned_user_gets_a_short_refusal_and_nothing_else():
    with nobody(6130), patched(account, "support_team", lambda: []):
        set_up(6130)
        phone = Phone(6130)
        phone.send("/settings")
        menu = phone.last
        assert store.ban(6130) is True and store.ban(6130) is False, "a ban, said once"
        assert 6130 not in [u.id for u in store.active_users()], "no cards"
        assert not store.user(6130).gets_cards

        for said in ("/start", "/settings", "/pause", "/resume", "/stop", "/help",
                     "/status", "привет"):
            assert phone.send(said) == [texts.BANNED], said
        with patched(account, "support_team", lambda: ["help_one", "help_two"]):
            assert phone.send("за что?") == ["Доступ к боту закрыт. Если это ошибка - "
                                             "напиши @help_one или @help_two."], \
                "and whom to tell, if there is one"
            assert phone.send("/support") == [texts.BANNED + " Если это ошибка - напиши "
                                              "@help_one или @help_two."], "support too"
        assert Phone(6130, chat_type="supergroup").send("/help") == [], \
            "nothing in a group: the refusal is theirs, not the chat's"
        edits = len(phone.edits)
        assert phone.tap(texts.PAUSE, menu) == texts.BANNED
        assert phone.press("pitch:1:1") == texts.BANNED, "a card's button too"
        assert len(phone.edits) == edits and not store.user(6130).paused, "and nothing changes"

        assert store.ban(6130, False) is True
        assert phone.send("/pause") == [texts.PAUSED], "unbanned, it all works again"

    # An admin is never turned away: the owner cannot lock themselves out.
    admin = 7
    saved = store.user(admin)
    store.join(admin, "Ops")
    store.ban(admin)
    try:
        replies = Phone(admin).send("/help")
        assert replies and replies != [texts.BANNED]
    finally:
        store.ban(admin, False)
        if saved is None:
            forget_users(admin)


def test_one_person_writing_faster_than_anybody_could_is_held_a_while():
    """Every command and tap was answered at once, and the answers share
    Telegram's ~30 messages a second with everyone's cards, on the one loop:
    one account in a loop held up the feed for all (R12-009). Past
    account.PACE_BURST at once, a person's DM is told so once, in their
    language, and then not handled at all — not a tap answered, not a banned
    user's refusal — for account.PACE_REST seconds; then it is answered
    again. An admin is never held, and a group's chat is not this."""
    flood, english = 6131, 6132
    clock = [1000.0]

    def press_unanswered(phone: Phone, data: str) -> None:
        toasts = len(phone.toasts)
        phone._feed(Update(update_id=1, callback_query=CallbackQuery(
            id="1", from_user=phone.who, chat_instance="ci", data=data,
            message=Message(message_id=phone.last, date=datetime.now(UTC), chat=phone.chat))))
        assert len(phone.toasts) == toasts, "held: not even the spinner is answered"

    assert account.PACE_REST == 30, "half a minute, as texts.TOO_FAST says"
    with nobody(flood, english), patched(account.pace, "clock", lambda: clock[0]):
        set_up(flood)
        phone = Phone(flood)
        for n in range(account.PACE_BURST):
            assert phone.send("/pause" if n % 2 else "/resume")[0] != texts.TOO_FAST, n
        assert phone.send("/pause") == [texts.TOO_FAST], "told once"
        paused = store.user(flood).paused
        assert phone.send("/pause") == phone.send("/resume") == phone.send("/help") == []
        press_unanswered(phone, "pitch:1:1")
        assert store.user(flood).paused == paused, "and nothing they sent was done"
        store.ban(flood)
        assert phone.send("/start") == [], "held before the gate: no refusal either"
        store.ban(flood, False)

        clock[0] += account.PACE_REST
        assert phone.send("/resume") == [texts.RESUMED], "half a minute on, answered again"
        clock[0] += account.PACE_BURST / account.PACE_RATE
        for _ in range(account.PACE_BURST):
            assert phone.press("u:e:go:menu") != texts.TOO_FAST, "the whole burst back"
        assert phone.press("u:e:go:menu") == texts.TOO_FAST, "a tap is told the same"

        # A stranger whose Telegram is in English is told in English.
        stranger = Phone(english, lang="en")
        answers = [stranger.send("/help") for _ in range(account.PACE_BURST + 2)]
        assert answers[-2:] == [[texts_en.TOO_FAST], []], answers[-2:]

        # A group's chat is not held, and an admin never is.
        group = Phone(flood, chat_type="supergroup")
        assert all(group.send("/help") for _ in range(account.PACE_BURST + 2))
        admin = Phone(7)
        assert all(admin.send("/help") != [texts.TOO_FAST]
                   for _ in range(account.PACE_BURST + 2))
        assert 7 not in account.pace.seen

        # Nobody busy for a minute is remembered.
        clock[0] += 3600
        Phone(english).send("/help")
        assert flood not in account.pace.seen and english in account.pace.seen
    account.pace.seen.clear()


# --- the old feed's subscribers ----------------------------------------------

def test_support_names_the_team_with_a_button_for_each_and_leads_back():
    """/support and «🛟 Поддержка» in the settings: the team by name, a
    button that opens each one's chat, the warning about anyone posing as
    them, and the way on — the settings once set up, the setup before."""
    team = ["x0Naezo", "unwinned"]
    with nobody(6140, 6141, 6142), patched(account, "support_team", lambda: team):
        set_up(6140)
        phone = Phone(6140)
        phone.send("/settings")
        assert texts.SUPPORT in phone.labels(), "the menu has the button"
        assert phone.tap(texts.SUPPORT) == ""
        text = phone.text()
        assert "@x0Naezo" in text and "@unwinned" in text, text
        assert "мошенник" in text and "единственные аккаунты" in text, text
        links = [b.url for b in phone.buttons() if b.url]
        assert links == ["https://t.me/x0Naezo", "https://t.me/unwinned"], links
        phone.tap(texts.SETTINGS)
        assert texts.MENU_HEAD in phone.text(), "and back to the settings"

        (answer,) = phone.send("/support")
        assert answer == text and texts.SETTINGS in phone.labels(), "the command is the screen"

        newcomer = Phone(6141)
        assert newcomer.send("/support") == [text]
        assert newcomer.labels()[-1] == texts.START, "before setup, the way to it"
        assert store.user(6141) is None, "and it makes nobody a user"

        group = Phone(6142, chat_type="supergroup")
        assert group.send("/support") == [text], "a group is answered too"
        assert all(b.url for b in group.buttons()), "with the links alone"


def test_paysupport_is_the_support_screen_and_asks_for_the_invoice_number():
    """Telegram's terms for bots that sell (§6.2.1) want /paysupport
    answered: it is /support's screen, which asks a payment question to name
    its invoice, in the menu beside /support in both languages."""
    from src.tgparser.delivery import texts_en

    with nobody(6143, 6144, 6145), patched(account, "support_team", lambda: ["x0Naezo"]):
        set_up(6143)
        phone = Phone(6143)
        (support,) = phone.send("/support")
        assert "номер счёта" in support, support
        assert phone.send("/paysupport") == [support]
        assert texts.SETTINGS in phone.labels(), "with the way on"
        newcomer = Phone(6144)
        assert newcomer.send("/paysupport") == newcomer.send("/support")
        assert store.user(6144) is None, "and it makes nobody a user"
        group = Phone(6145, chat_type="supergroup")
        assert group.send("/paysupport") == group.send("/support"), "a group is answered too"
    assert "invoice number" in texts_en.support_screen(["x0Naezo"])
    for commands in (texts.COMMANDS, texts_en.COMMANDS):
        names = [name for name, _ in commands]
        assert names.index("paysupport") == names.index("support") + 1, names


def test_the_old_subscribers_are_carried_over_and_invited_once():
    with tempfile.TemporaryDirectory() as tmp:
        path = f"{tmp}/old-feed.db"
        old = sqlite3.connect(path)
        old.execute("CREATE TABLE subscribers (user_id INTEGER PRIMARY KEY,"
                    " added_at INTEGER NOT NULL)")
        old.executemany("INSERT INTO subscribers VALUES (?, ?)",
                        [(6141, 1_700_000_000), (6142, 1_700_000_100), (6143, 1_700_000_200),
                         (6144, 1_700_000_300)])
        old.commit()
        old.close()

        sent: list[tuple[int, str, object]] = []

        async def telegram(chat_id, text, markup):
            if chat_id == 6143:
                # Blocked the bot since.
                raise TelegramForbiddenError(method=None, message="bot was blocked by the user")
            sent.append((chat_id, text, markup))
            return len(sent)

        with other_database(path):
            assert {u.id for u in store.to_invite()} == {6141, 6142, 6143, 6144}, \
                "every subscriber carried over, none lost"
            first = store.user(6141)
            assert first.legacy and not first.set_up and first.joined == 1_700_000_000
            assert not first.gets_cards, "and nothing is sent to them until they set up"
            # One came back on their own before the invitation went out.
            Phone(6144).send("/start")

            with patched(cfg, "dry_run", True):
                assert account.invite_old_subscribers() == 0
            assert store.outbox_waiting() == 0 and len(store.to_invite()) == 3, \
                "DRY_RUN queues nothing, and marks nothing as sent"

            assert account.invite_old_subscribers() == 3
            assert store.outbox_depth()["bulk"] == 3, \
                "queued in the outbox, after the cards, never sent in a loop of its own"
            assert account.invite_old_subscribers() == 0
            store.connect()  # a restart: the table is read again, the invitations not
            assert account.invite_old_subscribers() == 0
            store.set_flag(6142, "set_up", True)  # came back and set up before their turn
            flush(telegram)
            assert [c for c, *_ in sent] == [6141], \
                "never 6144, who came before it was queued, nor 6142, who set up before it went"
            assert not store.user(6143).reachable, "and who blocked the bot is marked so"
            text, markup = sent[0][1], sent[0][2]
            assert "Я обновился" in text and "минуту" in text and "формату работы" in text
            assert "ничего приходить не будет" in text, "what happens if they do nothing"
            (button,) = markup.inline_keyboard[0]
            assert button.text == texts.START and button.callback_data == "u:w:go:sec"
            assert account.invite_old_subscribers() == 0
            flush(telegram)
            assert len(sent) == 1 and store.outbox_waiting() == 0, \
                "once each, whatever happens after"
            assert {r[0] for r in store.conn().execute("SELECT user_id FROM subscribers")} \
                == {6141, 6142, 6143, 6144}, "the old table is left as it was"
            assert store.count_users() == 4, "and read into users once, not once a start"

            phone = Phone(6141)
            phone.press("u:w:go:sec", message_id=999)
            assert "Шаг 1 из 3" in phone.text(), "the invitation's button opens the setup"


# --- who gets cards ----------------------------------------------------------

def test_cards_go_to_set_up_active_users_only():
    """A card goes only to users who finished setup and are not paused,
    stopped, banned or unreachable — whatever their settings — and to nobody
    who has not finished setup."""
    ids = (6150, 6151, 6152, 6153, 6154, 6155)
    with nobody(*ids):
        for user_id in ids:
            set_up(user_id)
        store.join(6156, "Не настроил")
        store.set_flag(6151, "paused", True)
        store.set_flag(6152, "stopped", True)
        store.ban(6153)
        store.set_flag(6154, "reachable", False)
        store.set_flag(6155, "set_up", False)

        assert [c for c in bot._destinations(MATCHED) if c in ids + (6156,)] == [6150]
        sent_to = []
        with patched(cfg, "dry_run", False):
            for tier in ("a", "v"):
                payload = dict(MATCHED, title="Заказ для всех", tier=tier,
                               section="vacancy" if tier == "v" else "order")
                order_id = store.insert_order(f"m3 interim {tier}", payload, ["l"])
                asyncio.run(bot.deliver(order_id, payload, ["l"]))
                sent_to += [chat for chat, _, _ in flush()]
        assert [c for c in sent_to if c in ids + (6156,)] == [6150, 6150], \
            "an order and a vacancy, to the one user who gets cards"
    forget_users(6156)


def test_a_place_left_out_sends_nothing_from_it():
    """Where a card came from, as a user leaves it out: the platform, and
    LinkedIn apart from the forums though both come by mail. Only the places
    this host reads are offered, and a choice made while more were read
    keeps nothing back once SOURCES has shrunk to what the user left out —
    to one place, with no screen left to see it on, or to several."""
    picky, anyone = 6157, 6158
    with nobody(picky, anyone):
        set_up(picky, dataclasses.replace(everything(), exclude_places=["reddit", texts.LINKEDIN]))
        set_up(anyone)

        def who(source: str) -> list[int]:
            return [c for c in bot._destinations(dict(MATCHED, source=source))
                    if c in (picky, anyone)]

        assert who("reddit:forhire") == [anyone]
        assert who("mail:li:alerts") == who("mail:li") == [anyone], \
            "LinkedIn's alerts are LinkedIn's"
        assert who("mail:n8n") == [picky, anyone], "and the forums' mail is the forums'"
        assert who("hn:whoishiring") == who("telegram:-100555") == [picky, anyone]

        assert bot._places(["telegram", "mail", "mail:li"]) == [
            "telegram", texts.LINKEDIN, "mail"], "the mailbox brings both"
        assert bot._places(["telegram", "mail"]) == ["telegram", "mail"], \
            "and LinkedIn only while it reads the alerts (MAIL_LINKEDIN)"
        assert bot._places(["reddit", "hn", "boards"]) == ["reddit", "hn", "boards"]
        assert bot._places([]) == list(texts.PLACES), "before main() wires the names in"
        with patched(bot, "source_reads", lambda: ["telegram", "reddit"]):
            assert account.places() == ["telegram", "reddit"]
            assert who("reddit:forhire") == [anyone]
        with patched(bot, "source_reads", lambda: ["reddit"]):
            assert who("reddit:forhire") == [picky, anyone], \
                "one place read: nothing to choose, and nothing left out"
            assert account.own_numbers(store.user(picky))[1].get("place", 0) == 0
        with patched(bot, "source_reads", lambda: ["reddit", "mail", "mail:li"]):
            assert account.places() == ["reddit", texts.LINKEDIN, "mail"]
            assert who("reddit:forhire") == [anyone], "the forums still theirs"
        with patched(bot, "source_reads", lambda: ["reddit", "mail:li"]):
            assert who("reddit:forhire") == who("mail:li") == [picky, anyone], \
                "every place read left out is no feed at all: none is"

    # The reads of each source: its name, or what it says it reads.
    class Plain:
        name = "plain"

    class Mailbox:
        name = "box"

        def reads(self):
            return ["box", "box:li"]

    class Broken:
        name = "broken"

        def reads(self):
            raise RuntimeError("no")

    quiet = logging.getLogger("src.tgparser.core.registry")
    level = quiet.level
    quiet.setLevel(logging.CRITICAL)
    try:
        assert registry.reads([Plain(), Mailbox(), Broken()]) == [
            "plain", "box", "box:li", "broken"]
    finally:
        quiet.setLevel(level)
    from src.tgparser.sources.mail import adapter as mailbox
    with patched(mailbox, "LINKEDIN", False):
        assert mailbox.MailSource().reads() == ["mail"]
    with patched(mailbox, "LINKEDIN", True):
        assert mailbox.MailSource().reads() == ["mail", "mail:li"]


def test_a_repost_from_a_place_kept_reaches_who_left_out_the_first():
    """A repost is folded into its order and its card is not sent again;
    but one from a place none of the order's copies came from reaches the
    users who left those out and keep this one — once, whatever the reposts
    after it — and passes the check when its turn in the outbox comes."""
    picky, anyone = 6163, 6164
    with nobody(picky, anyone), patched(cfg, "dry_run", False):
        set_up(picky, dataclasses.replace(everything(), exclude_places=["mail"]))
        set_up(anyone)
        payload = dict(MATCHED, title="Бот для n8n", source="mail:n8n")
        order_id = store.insert_order("repost from a place kept", payload,
                                      ["https://community.n8n.io/t/1"])

        def sent() -> list[int]:
            return [chat for chat, _, _ in flush() if chat in (picky, anyone)]

        asyncio.run(bot.deliver(order_id, payload, ["https://community.n8n.io/t/1"]))
        assert sent() == [anyone]
        # A repost from the same place: nobody new.
        store.append_link(order_id, "https://community.n8n.io/t/2", "mail:n8n-questions")
        asyncio.run(bot.reposted(order_id, "mail:n8n-questions"))
        assert sent() == []
        # From Reddit, which they keep: theirs now, and only theirs.
        store.append_link(order_id, "https://reddit.com/r/n8n/1", "reddit:n8n")
        asyncio.run(bot.reposted(order_id, "reddit:n8n"))
        assert sent() == [picky]
        asyncio.run(bot.reposted(order_id, "reddit:n8n"))
        store.append_link(order_id, "https://reddit.com/r/forhire/2", "reddit:forhire")
        asyncio.run(bot.reposted(order_id, "reddit:forhire"))
        assert sent() == [], "told again, or reposted again there: nobody twice"
        asyncio.run(bot.reposted(order_id + 10_000, "reddit:n8n"))  # an order gone


def test_the_places_screen_takes_only_what_this_host_reads():
    """A button to leave out a place this host does not read — from a
    screen drawn when it did, or made up — is a stale button, and nothing is
    saved: left out now, it would take effect, unseen, the day it is read
    again. Putting one back is harmless and is done. What the owner sees of
    a user's places is what applies: nothing where there is no choice."""
    with nobody(6165):
        set_up(6165, dataclasses.replace(everything(), exclude_places=["hn"]))
        phone = Phone(6165)
        with patched(account, "places", lambda: ["telegram", "reddit"]):
            assert phone.press("u:e:src:hn:1") == texts.STALE
            assert phone.press("u:e:src:boards:1") == texts.STALE
            assert store.user(6165).settings.exclude_places == ["hn"]
            assert phone.press("u:e:src:hn:0") == texts.place_toast("hn", False)
            assert store.user(6165).settings.exclude_places == []
            store.save_settings(6165, dataclasses.replace(everything(), exclude_places=["reddit"]))
            user = store.user(6165)
            spans, kept = account.own_numbers(user)
            assert "📡 Исключённые источники: Reddit" in texts.user_html(
                user, spans, kept, places=account.places_apply())
            assert bot._spread([user])[2]["places"] == {"reddit": 1}
        with patched(account, "places", lambda: ["reddit"]):
            user = store.user(6165)
            spans, kept = account.own_numbers(user)
            assert "📡" not in texts.user_html(user, spans, kept, places=account.places_apply())
            assert not bot._spread([user])[2]["places"]


def test_reddit_is_said_to_be_on_pro_and_team_where_a_plan_has_none():
    """On Plus the places' screen has no Reddit to leave out and names the
    plans that have it, a button for it from before is stale, and /me says
    how many posts it had for them; on Pro it is a place as any other."""
    from src.tgparser.delivery import texts_en

    note = "👽 Reddit - на тарифах Pro и Team."
    button = texts.place_button("reddit", False)
    rows = [{"id": n, "payload": json.dumps(dict(MATCHED, source=source))}
            for n, source in enumerate(("reddit:forhire", "reddit:forhire", "hn:whoishiring"))]
    with nobody(6166), patched(store, "orders_since", lambda at: rows):
        set_up(6166)
        phone = Phone(6166)
        for plan, has in (("plus", False), ("pro", True)):
            store.set_plan(6166, plan)
            phone.send("/settings")
            phone.tap(texts.PARTS["src"])
            assert (button in phone.labels()) is has and (note in phone.text()) is not has, plan
            (me,) = phone.send("/me")
            assert ("ещё 2 карточки под твои настройки были только на Reddit" in me) is not has
            assert (note in me) is not has and "фильтры скрыли" not in me
            _, kept = account.own_numbers(store.user(6166))
            assert ("не их тариф 2" in texts.reach_line(kept)) is not has
        store.set_plan(6166, "plus")
        assert phone.press("u:e:src:reddit:1") == texts.STALE
        assert store.user(6166).settings.exclude_places == []
        # Reddit is not what is left to them once the rest is out.
        with patched(account, "places", lambda: ["telegram", "reddit"]):
            assert phone.press("u:e:src:telegram:1") == texts.LAST_PLACE
    assert note in texts.greeting() and "все карточки, кроме Reddit, сразу" in texts.greeting()
    assert "including Reddit" in texts_en.plan_gives("pro") and \
        "except Reddit" in texts_en.plan_gives("plus") and \
        "without Reddit" in texts_en.plan_gives("free")
    assert "Reddit is on the Pro and Team plans." in texts_en.greeting()


def test_every_order_does_not_parse_every_reader_s_settings_again():
    """Every order's fan-out reads every reader who gets cards
    (store.active_users), and parsing each profile's settings afresh was two
    thirds of it: a third of a second a post at 10k users, on the loop that
    sends the cards (R11-002). A profile whose settings are as they were is
    not parsed again; one saved since, added or deleted is read as it is."""
    first, second = 6166, 6167
    parsed: list[str] = []
    parse = vars(users.Settings)["from_json"]

    def counted(cls, text):
        parsed.append(text)
        return parse.__func__(cls, text)

    with nobody(first, second), patched(users.Settings, "from_json", classmethod(counted)):
        set_up(first)
        set_up(second, dataclasses.replace(everything(), min_budget_usd=300))
        mine = [u for u in store.active_users() if u.id in (first, second)]
        assert [u.settings.min_budget_usd for u in mine] == [0, 300]
        parsed.clear()
        again = {u.id: u for u in store.active_users()}
        assert not parsed, f"{len(parsed)} profile(s) parsed again"
        assert again[second].settings.min_budget_usd == 300

        store.save_settings(second, dataclasses.replace(everything(), min_budget_usd=900))
        extra = store.add_profile(first, dataclasses.replace(everything(), sections=["vacancy"]),
                                  5)
        again = {u.id: u for u in store.active_users()}
        assert len(parsed) == 2, parsed
        assert again[second].settings.min_budget_usd == 900, "saved since: read as it is"
        assert [s.sections for _, s in again[first].profiles] == [
            ["order", "vacancy"], ["vacancy"]]
        assert store.drop_profile(first, extra)
        again = {u.id: u for u in store.active_users()}
        assert [s.sections for _, s in again[first].profiles] == [["order", "vacancy"]]
        assert extra not in store._parsed, "a profile gone is forgotten"
        assert store.user(second).settings is not again[second].settings, \
            "a user read on their own is theirs to change"
    # patched() put back the method it read; the class gets its own back.
    users.Settings.from_json = parse


def test_a_user_who_blocked_the_bot_is_marked_unreachable_and_counted():
    """Telegram refusing a DM marks its user unreachable, counted for the
    owner's numbers rather than alerted one by one; their next message makes
    them reachable again."""
    import types as _types

    alerts = []

    async def refuse(chat_id, text, **_):
        raise TelegramForbiddenError(method=None, message="bot was blocked by the user")

    async def catch(text):
        alerts.append(text)

    today = store.day()
    before = store.user_stats(today, today).get("user:unreachable", 0)
    with card_readers(5777):
        with patched(bot, "bot", _types.SimpleNamespace(send_message=refuse)), \
                patched(bot, "alert", catch):
            asyncio.run(bot._send(5777, 0, "карточка"))
            assert not store.user(5777).reachable and 5777 not in \
                bot._destinations(MATCHED), "nothing is sent to them now"
            asyncio.run(bot._send(5777, 0, "карточка"))
            asyncio.run(bot._send(-100777, 5, "ответ на команду в группе"))
        assert alerts == [], "counted, not alerted"
        assert store.user_stats(today, today)["user:unreachable"] == before + 1, \
            "once per user, not once per refusal"
        Phone(5777).send("/help")
        assert store.user(5777).reachable and 5777 in bot._destinations(MATCHED), \
            "a message from them is the proof they unblocked it"


# --- a tap on an old screen --------------------------------------------------

def test_a_tap_on_an_old_screen_does_something_sensible():
    with nobody(6160, 6161):
        store.join(6160, "Вера")
        store.save_settings(6160, users.Settings(sections=["order"], niches={"dev": users.ALL}))
        phone = Phone(6160)

        assert phone.press("u:w:sub:video:editing:1") == texts.NICHE_GONE
        assert texts.TITLES["nic"] in phone.text(), "the screen where it can be chosen"
        assert store.user(6160).settings.niches == {"dev": users.ALL}, "and nothing added"
        assert phone.press("u:w:go:sub.video") == "" and texts.TITLES["nic"] in phone.text()

        for junk in ("u:w:sec:bogus:1", "u:w:bud:77", "u:w:sub:dev:uiux:1", "u:x:go:sec",
                     "u:w:sec:order:2", "u:w", "u:w:go:nowhere", "u:w:mkt:ZZ:1",
                     "u:w:sal:77", "u:w:nos:2", "u:w:fmt:shift:1", "u:w:fmt:remote:2",
                     "u:w:src:myspace:1", "u:w:src:reddit:2", "u:w:src:reddit"):
            assert phone.press(junk) == texts.STALE, junk
            assert texts.SUMMARY_HEAD in phone.text(), "the screen the user would be on"
        assert store.user(6160).settings == users.Settings(
            sections=["order"], niches={"dev": users.ALL}), "and nothing changed by any"

        # The setup's own screens, from someone who has finished it: the menu.
        store.set_flag(6160, "set_up", True)
        for data in ("u:w:go:sum", "u:w:go:hi", "u:w:go:done"):
            phone.press(data)
            assert texts.MENU_HEAD in phone.text(), data
        phone.press("u:w:sec:vacancy:1")
        assert texts.part(texts.TITLES["sec"]) in phone.text() and \
            phone.labels()[-1] == texts.PART_DONE and \
            store.user(6160).settings.sections == ["vacancy"], \
            "a setup screen's button still does what it says, as a part of the settings"
        assert phone.press("u:e:sec:vacancy:0") == "" and \
            store.user(6160).settings.sections == ["vacancy"], \
            "a button that offered to take a section off is from when a profile had two"

        # The budget, asked of someone with orders off: the summary it would
        # have been opened from.
        store.join(6161, "Глеб")
        store.save_settings(6161, users.Settings(sections=["vacancy"], niches={"video": users.ALL}))
        other = Phone(6161)
        assert other.press("u:w:go:bud") == texts.STALE, \
            "said to be a button of a screen that is gone: the summary may read as it did"
        assert texts.SUMMARY_HEAD in other.text()
        # And the salary and the format of someone with vacancies off: home,
        # the menu or the summary, and a salary tapped on a screen drawn
        # before is kept for when they are on.
        phone.press("u:e:sec:order:1")
        assert phone.press("u:e:go:sal") == texts.STALE
        assert texts.MENU_HEAD in phone.text()
        phone.press("u:e:go:fmt")
        assert texts.MENU_HEAD in phone.text()
        assert phone.press("u:e:sal:1000") == "" and texts.MENU_HEAD in phone.text()
        assert "💵" not in phone.text(), "no salary line with vacancies off"
        store.join(6162, "Орест")
        store.save_settings(6162, users.Settings(sections=["order"], niches={"dev": users.ALL}))
        third = Phone(6162)
        third.press("u:w:go:sal")
        assert texts.SUMMARY_HEAD in third.text()
        third.press("u:w:go:fmt")
        assert texts.SUMMARY_HEAD in third.text()
        # A filter asked for before the questions are answered: the question.
        store.save_settings(6162, users.Settings(sections=["order"]))
        assert third.press("u:e:go:mkt") == texts.NEED_NICHE and \
            texts.TITLES["nic"] in third.text()
        forget_users(6162)

        # A screen Telegram will not edit any more comes as a new message; one
        # that would come out the same is left as it is.
        phone.fail_edit = "Bad Request: message can't be edited"
        sent = len(phone.sent)
        phone.press("u:e:go:menu")
        assert len(phone.sent) == sent + 1 and texts.MENU_HEAD in phone.sent[-1]
        phone.fail_edit = "Bad Request: message is not modified"
        phone.press("u:e:go:menu")
        assert len(phone.sent) == sent + 1, "not modified is not a failure"



def test_every_screen_fits_telegram_and_never_dead_ends():
    """Every button's data within Telegram's 64 bytes, every label within
    the share of a phone's width its row gives it, every screen with a way
    on and a way back: «Назад» in the setup, and in a part of the settings
    its «Готово» — back to where the part was opened — on every screen."""
    user = users.User(id=1, settings=users.Settings(
        sections=list(facts.SECTIONS),
        niches={n.key: [s.key for s in n.subs] for n in catalog.CATALOG},
        min_budget_usd=users.BUDGETS[-1], min_salary_usd=users.SALARIES[-1],
        exclude_formats=["office"],
        exclude_countries=[m.country for m in users.MARKETS],
        exclude_currencies=[m.currency for m in users.MARKETS if m.currency]))
    questions = ["sec", "nic", *(f"sub.{n.key}" for n in catalog.CATALOG)]
    filters = list(account._FILTERS)
    # The screens `go` hands to `render`, by who asks: a filter is a part of
    # the settings even before the setup is done.
    shown = {
        False: [(account.WIZARD, x) for x in ["hi", *questions, "sum", "done"]]
               + [(account.EDIT, x) for x in filters],
        True: [(account.EDIT, x) for x in [*questions, *filters, "menu", "me", "sup"]],
    }
    # The longest label that is not cut short in a row of this many buttons.
    room = {1: 40, 2: account.WIDE, 3: 10}
    for set_up_, screens in shown.items():
        user.set_up = set_up_
        for mode, screen in screens:
            text, markup = account.render(user, mode, screen)
            buttons = [b for row in markup.inline_keyboard for b in row]
            assert buttons, (mode, screen)
            for row in markup.inline_keyboard:
                for b in row:
                    # A link opens a chat and reaches no handler.
                    assert b.url or len(b.callback_data.encode()) <= 64, b.callback_data
                    assert len(b.text) <= room[len(row)], (screen, [x.text for x in row])
            assert "tier" not in text and "payload" not in text
            labels = [b.text for b in buttons]
            if mode == account.EDIT and screen not in ("menu", "me", "sup"):
                done = texts.PART_DONE if set_up_ else texts.PART_TO_SUMMARY
                assert account._button(done, account.EDIT, "go", account.home(user)) in \
                    markup.inline_keyboard[-1], (screen, labels)
                # A part of one screen: nothing to go «Назад» to that its
                # «Готово» does not already reach.
                assert (texts.BACK in labels) == screen.startswith("sub."), (screen, labels)
            elif screen not in ("hi", "done", "menu", "me", "sup"):
                assert texts.BACK in labels, (mode, screen)


# --- plans -------------------------------------------------------------------

def test_one_place_decides_what_a_plan_allows():
    free, plus, pro = users.allows("free"), users.allows("plus"), users.allows("pro")
    team = users.allows("team")
    assert set(users.PLANS) == {"free", "plus", "pro", "team"} and users.DEFAULT_PLAN == "free"
    assert (team.profiles, team.delay, team.daily, team.group) == (7, 0, None, True), \
        "Team: seven profiles, at once and unlimited, into a group"
    assert not (free.group or plus.group or pro.group), "only Team goes to a group"
    assert (free.profiles, free.delay, free.daily) == (1, 2 * 3600, 3), \
        "Free: one profile, three cards a day, two hours late"
    assert (plus.profiles, plus.delay, plus.daily) == (2, 0, None)
    assert users.more_profiles(1) == [(2, "plus"), (5, "pro")], "Team is a group's"
    assert users.more_profiles(2) == [(5, "pro")] and users.more_profiles(5) == []
    assert (pro.profiles, pro.delay, pro.daily) == (5, 0, None)
    assert free.filters and plus.filters and pro.filters, "every plan has the filters"
    assert users.allows("gold") == free and users.allows(None) == free, \
        "a plan nobody knows is the default's"
    assert users.User(id=1).plan == "free" and users.User(id=1).allows == free

    # Nothing else in the code checks a plan by its name.
    src = pathlib.Path(__file__).parent.parent / "src" / "tgparser"
    for path in src.rglob("*.py"):
        if path.name == "users.py" and path.parent.name == "core":
            continue
        code = path.read_text()
        names = "|".join(map(re.escape, users.PLANS))
        assert not re.search(rf"plan\s*(==|!=|\bin\b)|PLANS\[|[=!]=\s*[\"']({names})[\"']",
                             code), path

    # And what it decides is what the screens follow: a plan with no filters
    # walks no budget and no countries.
    with nobody(6170), patched(users, "PLANS", dict(users.PLANS, lite=users.Allows(filters=False))):
        store.join(6170, "Лайт")
        store.conn().execute("UPDATE users SET plan = 'lite' WHERE user_id = 6170")
        store.conn().commit()
        phone = Phone(6170)
        phone.press("u:w:go:sec")
        phone.tap("📝 Заказы")
        phone.tap(texts.NEXT)
        phone.tap("🎬 Видео")
        phone.tap(texts.NEXT)
        phone.tap(texts.NEXT)
        assert texts.SUMMARY_HEAD in phone.text() and "💰" not in phone.text()
        assert "💵" not in phone.text() and "Формат" not in phone.text()
        assert texts.SUMMARY_FILTERS not in phone.text() and \
            phone.labels() == [texts.DONE, texts.BACK], "no filters, none offered"


# --- the record and the settings ---------------------------------------------

def test_settings_are_stored_in_the_payload_s_own_keys_and_codes():
    """What M4's matching compares: the sections, niches and codes a post's
    facts carry, so a setting and a payload compare with no translation."""
    s = users.Settings()
    assert s.missing() == "sections" and not s.sections and s.min_budget_usd == 0
    assert s.show_no_budget and not s.exclude_countries, "nothing left out by default"
    assert s.min_salary_usd == 0 and s.show_no_salary and not s.exclude_formats, \
        "nor of the vacancies"
    users.set_section(s, "vacancy", True)
    users.set_section(s, "order", True)
    assert s.sections == ["order"] and s.missing() == "niches", "a profile has one section"
    users.set_niche(s, "video", True)
    users.set_niche(s, "dev", True)
    assert list(s.niches) == ["dev"] and s.niches["dev"] == users.ALL, "and one niche"
    users.set_sub(s, "dev", "bots", True)
    users.set_sub(s, "dev", "frontend", True)
    assert s.niches["dev"] == ["frontend", "bots"], "catalog order"
    users.set_sub(s, "dev", "frontend", False)
    users.set_sub(s, "dev", "bots", False)
    assert s.niches["dev"] == users.ALL, "none left of a niche still chosen is all of it"
    users.set_sub(s, "dev", "bots", True)
    users.set_sub(s, "dev", users.ALL, True)
    assert s.niches["dev"] == users.ALL
    users.set_niche(s, "dev", True)
    assert s.niches["dev"] == users.ALL, "turned on again, it keeps what it had"
    users.set_market(s, users.market("BY"), True)
    assert (s.exclude_countries, s.exclude_currencies) == (["BY"], ["BYN"])
    # Where the user lives: a region the code knows, or none.
    assert s.home_region is None, "nobody asked"
    users.set_home(s, "eu")
    assert s.home_region == "eu"
    assert users.Settings.from_json(s.to_json()).home_region == "eu"
    assert users.Settings.from_json('{"home_region": "mars"}').home_region is None
    assert users.Settings.from_json('{"home_region": ["eu"]}').home_region is None
    users.set_home(s, "atlantis")
    assert s.home_region is None
    assert [r.key for r in users.REGIONS] == list(facts.REGIONS), "every region on the screen"
    # The USA alone: the dollar is paid the world over, so it stays.
    users.set_market(s, users.market("US"), True)
    assert (s.exclude_countries, s.exclude_currencies) == (["BY", "US"], ["BYN"])
    users.set_market(s, users.market("US"), False)
    assert (s.exclude_countries, s.exclude_currencies) == (["BY"], ["BYN"])
    # A work format, as a sub-niche: the first one picked narrows to it, and
    # all of them or none of them is every format again.
    users.set_format(s, "hybrid", True)
    assert s.exclude_formats == ["remote", "office"], "the facts' order"
    users.set_format(s, "hybrid", False)
    assert s.exclude_formats == [], "the last one taken off leaves every format, never none"
    users.set_format(s, "office", True)
    users.set_format(s, users.ALL, True)
    assert s.exclude_formats == []
    for wanted in facts.WORK_FORMATS:
        users.set_format(s, wanted, True)
    assert s.exclude_formats == [], "all of them picked is every format"
    users.set_format(s, "remote", True)
    users.set_format(s, "office", True)
    assert s.exclude_formats == ["hybrid"]
    users.set_place(s, "reddit", True)
    users.set_place(s, "hn", True)
    users.set_place(s, "reddit", True)
    assert s.exclude_places == ["hn", "reddit"], "each once"
    users.set_place(s, "hn", False)
    assert s.exclude_places == ["reddit"]
    assert s.missing() is None

    for m in users.MARKETS:
        assert re.fullmatch(r"[A-Z]{2}", m.country), m
        # A currency of its own, with a rate and a sign; or neither, as the
        # dollar, which is never left out with a country.
        assert (m.currency in facts.RATES and m.sign) if m.currency else m.sign is None, m
    assert all(isinstance(b, int) for b in users.BUDGETS) and users.BUDGETS[0] == 0
    assert users.SALARIES[0] == 0 and list(users.SALARIES) == sorted(set(users.SALARIES))
    assert set(s.exclude_formats) <= set(facts.WORK_FORMATS)
    for section in s.sections:
        assert section in facts.SECTIONS
    for niche, subs in s.niches.items():
        assert niche in catalog.NICHES
        assert subs == users.ALL or set(subs) <= {x.key for x in catalog.NICHES[niche].subs}

    again = users.Settings.from_json(s.to_json())
    assert again == s and json.loads(s.to_json())["niches"] == {"dev": "*"}
    junk = users.Settings.from_json('{"sections": ["order", "smm"], "niches": {"dev": [],'
                                    ' "gone": ["x"]}, "min_budget_usd": "lots",'
                                    ' "show_no_budget": false, "exclude_countries": "RU",'
                                    ' "min_salary_usd": -5, "show_no_salary": "no",'
                                    ' "exclude_formats": ["office", "shift", "remote", "hybrid"]}')
    assert junk == users.Settings(sections=["order"], niches={"gone": ["x"]},
                                  show_no_budget=False), junk
    old = users.Settings.from_json('{"sections": ["vacancy"], "niches": {"dev": "*"}}')
    assert (old.min_salary_usd, old.show_no_salary, old.exclude_formats) == (0, True, []), \
        "settings saved before the vacancies' filters leave nothing out"
    assert old.exclude_places == [], "nor those saved before the places"
    assert users.Settings.from_json('{"exclude_places": "reddit"}').exclude_places == [] and \
        users.Settings.from_json('{"exclude_places": ["hn", 5]}').exclude_places == ["hn"]
    assert junk.missing() == "niches", "a niche the catalog no longer has is no niche"
    assert users.Settings.from_json("not json") == users.Settings()


def test_the_user_record_keeps_who_they_are():
    with nobody(6180):
        assert store.seen_user(6180, "Кто-то") is None, "a command alone makes nobody a user"
        first = store.join(6180, "Дана", "dana")
        assert (first.name, first.username, first.plan) == ("Дана", "dana", "free")
        assert first.joined == first.active and first.reachable and not first.legacy
        store.conn().execute("UPDATE users SET active = 0 WHERE user_id = 6180")
        store.conn().commit()
        again = store.seen_user(6180, "Дана Н.", None)
        assert again.active >= first.joined and again.name == "Дана Н."
        assert again.username == "dana", "a name Telegram did not send is not forgotten"
        assert store.join(6180).joined == first.joined, "joined once"
        try:
            store.set_flag(6180, "plan", True)
        except ValueError:
            pass
        else:
            raise AssertionError("only the flags are flags")


# --- the menu and /help ------------------------------------------------------

def test_users_see_their_commands_and_admins_theirs_too():
    names = [name for name, _ in bot.PUBLIC_COMMANDS]
    assert names == ["start", "settings", "me", "tariff", "pause", "resume", "stop", "support",
                     "paysupport", "help"], \
        "the three that turn the feed off and on together, /help last"
    assert not set(names) & {n for n, _ in bot.ADMIN_COMMANDS}

    published, said = {}, {}

    async def set_my_commands(commands, scope=None, language_code=None):
        where = type(scope).__name__ + str(getattr(scope, "chat_id", ""))
        published[where] = [c.command for c in commands]
        said[where, language_code] = commands[-1].description

    import types as _types
    with patched(bot, "bot", _types.SimpleNamespace(set_my_commands=set_my_commands)):
        asyncio.run(bot._publish_commands())
    assert published["BotCommandScopeAllPrivateChats"] == names
    assert published["BotCommandScopeAllGroupChats"] == ["settings", "here", "help"]
    assert published["BotCommandScopeChat7"] == names + [n for n, _ in bot.ADMIN_COMMANDS]
    for scope in ("BotCommandScopeAllPrivateChats", "BotCommandScopeAllGroupChats"):
        assert said[scope, None] == "what I can do", "English for a Telegram in any language"
        assert {said[scope, code] for code in account.READ_RUSSIAN} == {"что я умею"}


def test_help_says_what_the_bot_does_in_russian():
    text = bot.help_text(admin=False)
    for words in ("Что я умею", "📝 Заказы", "💼 Вакансии", "бесплатн", "/settings"):
        assert words in text, words
    for n in catalog.CATALOG:
        assert n.label[:1].lower() + n.label[1:] in text, n.label
    for name, _ in bot.PUBLIC_COMMANDS:
        assert f"/{name}" in text
    assert "/status" not in text and "Блок" not in text and "/stats" not in text, \
        "a user is not shown what only admins can do"
    admin = bot.help_text(admin=True)
    assert "/status" in admin and "Блок" in admin and admin.startswith(text)

    # Where the posts come from, said the same way here and in the greeting,
    # and true: forums and LinkedIn by their letters, not «рассылки бирж».
    greeting = texts.greeting()
    for words in ("Telegram", "Reddit", "Hacker News", "LinkedIn", "форумы"):
        assert words in text and words in greeting, words
    assert "бирж" not in text and "бирж" not in greeting
    assert "как только нахожу" in greeting and "последние сутки" in greeting, \
        "what comes, when - a feed is read every few minutes, so no «сразу» - " \
        "and what the setup ends with"

    # «Отписал» is a mark for oneself, and every place that names it says so
    # in the same words: the answer to the tap, the menu, /help, /me.
    assert "только тебе" in texts.PITCH_ON and "только тебе" in text
    assert "отклик отправлен" in texts.PITCH_ON and "отклик отправлен" in text
    assert "отклики" in dict(bot.PUBLIC_COMMANDS)["me"]
    # What tells a pause from a stop, and a menu Telegram does not cut short.
    assert "Пауза останавливает только карточки" in text and "/stop" in text
    assert "потом не придёт" in text and "потом не придёт" in texts.PAUSED, \
        "and what is found while paused is not sent after: said where the pause is"
    assert all(len(about) <= texts.COMMAND_CHARS for _, about in texts.COMMANDS)


# --- /me ---------------------------------------------------------------------

def test_me_counts_a_user_s_cards_and_marks_over_a_week_and_a_month():
    """The user's own numbers, as delivery and «Отписал» wrote them: a line
    a range — one that adds nothing left out — then the week by section,
    with its marks, niche and place."""
    reader = 6190
    feed = "telegram:-1006190"
    label = {n.key: f"{n.icon} {n.label}" for n in catalog.CATALOG}
    dev = dict(MATCHED, title="Бот на aiogram", source=feed, niches={"dev": ["bots"]})
    both = dict(dev, title="Лендинг с дизайном", niches={"dev": [], "design": []})
    vacancy = dict(dev, title="Дизайнер в штат", tier="v", section="vacancy",
                   niches={"design": []}, source="mail:li:42")
    phone = Phone(reader)

    def me() -> str:
        (answer,) = phone.send("/me")
        return answer

    try:
        assert texts.NOT_SET_UP in me(), "nothing to count before setup"
        assert phone.labels() == [texts.START]
        with card_readers(reader), patched(cfg, "dry_run", False), \
                patched(store, "orders_since", lambda at: []):
            assert texts.ME_EMPTY in me() and phone.labels() == [texts.SETTINGS]
            orders = []
            for n, payload in enumerate((dev, both, vacancy)):
                orders.append(store.insert_order(f"me fixture {n} {payload['title']}",
                                                 payload, ["l"]))
                asyncio.run(bot.deliver(orders[-1], payload, ["l"]))
            assert sorted(c for c, _, _ in flush() if c == reader) == [reader] * 3
            settings = store.user(reader).settings
            assert store.mark(orders[1], reader, True,
                              match.counted(settings, both, "pitched", "telegram"))

            # A user of today: the week says what today cannot, and the month
            # and «всё время» would only say the week again.
            lines = me().split("\n")
            assert lines[0] == texts.ME_HEAD and "статистика" in texts.ME_HEAD.lower()
            assert lines[1:5] == ["", "<b>Карточек пришло</b>",
                                  "Сегодня: <b>3</b> · 📨 Отклики: 1",
                                  "За 7 дней: <b>3</b> · 📨 Отклики: 1"], \
                "a line a range, and no share of three cards"
            assert lines[5:] == [
                "", "<b>Что пришло за 7 дней</b>",
                "📝 Заказы 2 (📨 1) · 💼 Вакансии 1",
                f"Ниши: {label['dev']} 2 · {label['design']} 2",
                texts.ME_OVERLAP,
                "Откуда: 💬 Telegram 2 · 🟦 LinkedIn 1",
            ], lines

            # Older days, written as delivery would have: one 10 days ago, in
            # the month and not the week, and one 40 days ago, in neither.
            for ago, n in ((10, 5), (40, 100)):
                store.conn().executemany(
                    "INSERT INTO user_days (user_id, day, kind, n) VALUES (?,?,?,?)",
                    [(reader, store.day(-ago), kind, n)
                     for kind in ("cards", "cards:order", "cards:niche:video")])
            store.conn().commit()
            lines = me().split("\n")
            assert lines[2:7] == ["<b>Карточек пришло</b>",
                                  "Сегодня: <b>3</b> · 📨 Отклики: 1",
                                  "За 7 дней: <b>3</b> · 📨 Отклики: 1",
                                  "За 30 дней: <b>8</b> · 📨 Отклики: 1",
                                  "За всё время: <b>108</b> · 📨 Отклики: 1 (1%)"], lines
            assert lines[8:10] == ["<b>Что пришло за 7 дней</b>",
                                   "📝 Заказы 2 (📨 1) · 💼 Вакансии 1"], \
                "one range broken down, the week"
            assert len("\n".join(lines)) < 700
            # A week with nothing in it: the month is the one broken down.
            month = {"cards": 5, "cards:order": 5, "cards:niche:video": 5}
            quiet = texts.numbers_lines([(1, {}), (7, {}), (30, month), (0, month)])
            assert quiet[-3:] == ["<b>Что пришло за 30 дней</b>", "📝 Заказы 5",
                                  f"Ниши: {label['video']} 5"] and texts.ME_OVERLAP not in quiet

            store.mark(orders[1], reader, False)
            assert "Отклики" not in me() and "📨 1" not in me(), "a mark taken back is taken off"
            assert me().endswith(texts.ME_NO_MARKS) and texts.PITCH_BUTTON in texts.ME_NO_MARKS, \
                "and whoever has none is told what the button is for"
            # A share is said from ME_SHARE_FROM cards on, and never of more
            # marks than cards: a mark of today on a card of another week.
            assert texts._marked(0, 1) == " · 📨 Отклики: 1" and texts._marked(5, 0) == ""
            assert "%" not in texts._marked(texts.ME_SHARE_FROM - 1, 5)
            assert texts._marked(texts.ME_SHARE_FROM, 5).endswith("(25%)")
            assert "%" not in texts._marked(texts.ME_SHARE_FROM, 21)
            store.set_flag(reader, "paused", True)
            assert texts.ME_OFF[texts.PAUSED_STATE] in me() and "/resume" in me(), \
                "a paused feed says so, and how to resume it"
            assert phone.labels() == [texts.RESUME, texts.SETTINGS], "by a button too"
            store.set_flag(reader, "stopped", True)
            assert texts.ME_OFF[texts.STOPPED_STATE] in me() and "на паузе" not in me(), \
                "and a stopped one is stopped, whatever it was before"
            store.set_flag(reader, "stopped", False)

            # The numbers are a screen of the settings: a tap to the menu and back,
            # in place.
            edits = len(phone.edits)
            phone.tap(texts.SETTINGS)
            assert texts.MENU_HEAD in phone.text() and texts.STATS in phone.labels()
            phone.tap(texts.STATS)
            assert texts.ME_HEAD in phone.text() and len(phone.edits) == edits + 2
    finally:
        store.conn().execute("DELETE FROM user_days WHERE user_id = ?", (reader,))
        store.conn().execute("DELETE FROM marks WHERE user_id = ?", (reader,))
        store.conn().execute("DELETE FROM stats WHERE source = ?", (feed,))
        store.conn().commit()
        forget_users(reader)


def test_me_says_what_the_user_s_filters_kept_from_them():
    """Of the posts of the last week in the user's sections and niches, how
    many each of their own filters kept back — counted off the orders when
    asked, each post once, under the first filter it fails."""
    reader = 6191
    mine = users.Settings(sections=["order", "vacancy"], niches={"dev": users.ALL},
                          min_budget_usd=300, show_no_budget=False, min_salary_usd=2000,
                          exclude_formats=["office"], exclude_countries=["RU"],
                          exclude_currencies=["RUB"], exclude_places=["reddit"],
                          home_region="cis")
    order = dict(MATCHED, budget_usd=500, currency="USD")
    job = dict(MATCHED, tier="v", section="vacancy", budget_usd=3000, work_format="remote")
    posts = [
        order,                                             # theirs
        dict(order, budget_usd=100),                       # budget
        dict(order, budget_usd=50, country="RU"),          # budget, before the country
        dict(order, budget_usd=None),                      # no_budget
        dict(order, country="RU"),                         # country
        dict(order, currency="RUB"),                       # currency
        dict(job, budget_usd=1000),                        # salary
        dict(job, work_format="office"),                   # format
        dict(job, budget_usd=None),                        # theirs: shown without a salary
        dict(order, niches={"design": []}, budget_usd=5),  # not their niche: nobody's filter
        dict(order, tier="b", budget_usd=5),               # doubtful: goes to nobody anyway
        dict(order, budget_usd=5, source="reddit:forhire"),  # place, before the budget
        dict(order, only_from=["us"]),                     # only_from
        dict(order, only_from=["cis", "eu"]),              # theirs: their region is one
    ]
    rows = [{"id": n, "payload": json.dumps(p)} for n, p in enumerate(posts)]
    with nobody(reader), patched(store, "orders_since", lambda at: rows):
        set_up(reader, mine)
        user = store.user(reader)
        _, kept = account.own_numbers(user)
        assert kept == {"place": 1, "budget": 2, "no_budget": 1, "country": 1, "currency": 1,
                        "salary": 1, "format": 1, "only_from": 1, texts.FITS: 3,
                        match.NICHE: 1}, kept
        phone = Phone(reader)
        (answer,) = phone.send("/me")
        lines = answer.split("\n")
        head = lines.index("🔎 <b>За 7 дней фильтры скрыли 9 карточек:</b>")
        assert lines[head + 1:] == [
            "📡 источник: Reddit - 1",
            "💰 бюджет ниже $300 - 2", "💰 бюджет не указан - 1",
            "💵 зарплата ниже $2 000 в месяц - 1",
            "🏠 формат работы: офис - 1", "🌍 страна или её валюта: Россия - 2",
            "🛂 только для других регионов (твой - СНГ) - 1",
            texts.KEPT_ASK,
        ], lines
        assert texts.SETTINGS in texts.KEPT_ASK, "each line names what is set, and where"
        assert texts.ME_EMPTY in answer, "no card yet, and why is right under it"
        assert phone.labels() == [texts.SETTINGS], "and the settings are a tap away"

        # Nothing kept back, nothing said; and a plan without the filters
        # keeps nothing back, whatever the settings say.
        store.save_settings(reader, everything())
        assert "🔎" not in phone.send("/me")[0]
        store.save_settings(reader, mine)
        with patched(users, "PLANS", dict(users.PLANS, lite=users.Allows(filters=False))):
            store.set_plan(reader, "lite")
            assert not set(account.own_numbers(store.user(reader))[1]) & set(match.FILTERS)

    # Asked for how far back the orders are kept, and no further.
    asked = []
    with nobody(reader), patched(store, "orders_since", lambda at: asked.append(at) or []):
        set_up(reader)
        account.own_numbers(store.user(reader))
    assert abs(asked[0] - (store.now() - texts.KEPT_DAYS * 86400)) < 5
    assert texts.KEPT_DAYS * 86400 <= store.CLAIM_KEEP, "no further back than orders are kept"


def test_me_asked_again_and_again_counts_the_week_once():
    """What the filters kept is a week of orders held against the user's
    filters, on the loop that sends everyone's cards: one user repeating /me,
    or tapping «Мои цифры», ran it every time (R11-001). Asked again within
    account.KEPT_FRESH, the count is the one just made — the cards are read
    afresh each time — and anything that changes it asks anew: the user's
    settings or plan, the places read, the time running out."""
    reader = 6192
    rows = [{"id": n, "payload": json.dumps(dict(MATCHED, budget_usd=b, currency="USD"))}
            for n, b in enumerate((100, 500, 900))]
    asked = []

    def orders_since(at):
        asked.append(at)
        return rows

    with nobody(reader), patched(store, "orders_since", orders_since):
        set_up(reader, dataclasses.replace(everything(), min_budget_usd=300,
                                           show_no_budget=False))
        account._kept.clear()
        phone = Phone(reader)
        first = phone.send("/me")[0]
        assert "бюджет ниже $300 - 1" in first, first
        for _ in range(5):
            assert phone.send("/me") == [first]
        phone.tap(texts.SETTINGS)
        phone.tap(texts.STATS)
        assert len(asked) == 1, asked

        store.save_settings(reader, dataclasses.replace(everything(), min_budget_usd=600,
                                                        show_no_budget=False))
        assert "бюджет ниже $600 - 2" in phone.send("/me")[0], "settings changed: asked anew"
        store.set_plan(reader, "free")
        phone.send("/me")
        with patched(account, "places", lambda: ["telegram"]):
            phone.send("/me")
        assert len(asked) == 4, asked
        with patched(account, "KEPT_FRESH", 0):
            phone.send("/me")
        assert len(asked) == 5, "a minute on, counted again"
