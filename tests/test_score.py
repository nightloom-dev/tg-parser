"""Stage 3: the score, the profile it reads, and the vacancy check.

Run through test_pipeline.py at the repo root.
"""

import asyncio
import json
import os
import time

from src.tgparser.core import config, llm, notify, pipeline, profile, store
from src.tgparser.core.config import cfg
from src.tgparser.core.models import Post
from src.tgparser.delivery import telegram as bot
from src.tgparser.sources.telegram import adapter as reader
from tests.helpers import (
    ORDER,
    SOLIDITY,
    STAKING,
    gibberish,
    journalled,
    post,
    profile_dir,
)

BROKEN_SCORE = {
    "role": "Backend GraphQL",
    "stack": ["GraphQL", "Apollo"],
    "description": "Поднять GraphQL-шлюз перед тремя REST-сервисами, с кешированием.",
}
RUST_JOB = {
    "role": "Rust-разработчик",
    "stack": ["Rust", "Tokio"],
    "description": "Штатная позиция в офисе в Казани, оклад, полный день.",
}


def test_score_rides_along_with_the_order():
    """A new order gets stage 3's verdict next to its draft, stored with the
    card so a repost's refresh and /last redraw it — and the message itself is
    kept whole, for the card's text link."""
    assert config.Config.score_tiers == frozenset({"a", "b"}), "on out of the box, both tiers"
    scored, sent = [], []

    async def fake_parse(context, candidate, about=""):
        return dict(SOLIDITY, tier="a", reject=None, is_order=True, client="@defi")

    async def fake_score(payload, text, posted_at=0):
        scored.append((payload["role"], text, posted_at))
        # A repost folded in while the score is on its way: its refresh finds
        # no card to edit yet, so the card has to go out with its link on it.
        store.append_link(store.last_orders(1)[0]["id"], "https://t.me/c/5/2")
        return {"n": 5, "summary": "Наш стек, бюджет впритык", "cases": [], "stale": False}

    async def fake_draft(payload, text):
        assert payload["score"]["n"] == 5, \
            "while the score can keep the card from everyone, the draft waits for it"
        return "Привет! Контракт — это к нам."

    async def fake_deliver(order_id, payload, links):
        sent.append((order_id, payload, links))

    saved = llm.parse, llm.score_order, llm.draft_reply, notify.deliver, cfg.score_tiers
    llm.parse, llm.score_order, llm.draft_reply = fake_parse, fake_score, fake_draft
    notify.deliver, cfg.score_tiers = fake_deliver, frozenset({"a", "b"})
    try:
        asyncio.run(pipeline._handle(Post(
            source=reader.source_key(-1015), external_id="1", text=STAKING,
            url="https://t.me/c/5/1", author="@defi", created_at=1_700_000_000,
        )))
    finally:
        llm.parse, llm.score_order, llm.draft_reply, notify.deliver, cfg.score_tiers = saved

    assert scored == [("Solidity-разработчик", STAKING, 1_700_000_000)], \
        "the model gets the parsed fields, the client's own words and when they were posted"
    order_id, payload, links = sent[0]
    assert payload["score"]["n"] == 5 and payload["reply"].startswith("Привет!")
    assert links == ["https://t.me/c/5/1", "https://t.me/c/5/2"], \
        "a repost that landed while the card waited is on the card"
    row = store.get_order(order_id)
    stored = json.loads(row["payload"])
    assert stored["score"] == payload["score"] and stored["reply"] == payload["reply"], \
        "a restart loses neither"
    assert row["text"] == STAKING, "the message is kept whole, not only stage 2's retelling"
    assert "5/5" in bot.render(stored, json.loads(row["links"]))


def test_a_score_that_breaks_never_costs_the_card():
    """score_order promises not to raise. If it ever does, the order is already
    stored and counted — a card not sent now is never sent."""
    sent = []

    async def fake_parse(context, candidate, about=""):
        return dict(BROKEN_SCORE, tier="a", reject=None, is_order=True, client="@gql")

    async def fake_score(payload, text, posted_at=0):
        raise AttributeError("'int' object has no attribute 'get'")

    async def fake_draft(payload, text):
        return None

    async def fake_deliver(order_id, payload, links):
        sent.append(payload)

    saved = llm.parse, llm.score_order, llm.draft_reply, notify.deliver, cfg.score_tiers
    llm.parse, llm.score_order, llm.draft_reply = fake_parse, fake_score, fake_draft
    notify.deliver, cfg.score_tiers = fake_deliver, frozenset({"a", "b"})
    try:
        asyncio.run(pipeline._handle(post(
            reader.source_key(-1017), "1", "Нужен GraphQL-шлюз перед тремя REST-сервисами.",
            "https://t.me/c/7/1", "@gql",
        )))
    finally:
        llm.parse, llm.score_order, llm.draft_reply, notify.deliver, cfg.score_tiers = saved
    assert len(sent) == 1 and "score" not in sent[0], "the card goes out, without a score"


def test_tiers_it_cannot_read_stop_the_start():
    """Scoring and drafts are on unless SCORE_TIERS and REPLY_TIERS say
    otherwise, so `true` or `1` must not quietly read as "off"."""
    for name in ("SCORE_TIERS", "REPLY_TIERS"):
        try:
            for value, ok in (("a b", True), ("A", True), ("", True), ("true", False), ("1", False)):
                os.environ[name] = value
                try:
                    config.validate()
                except SystemExit as exc:
                    assert not ok and name in str(exc), (name, value)
                else:
                    assert ok, f"{name}={value!r} must stop the start"
        finally:
            os.environ.pop(name, None)


def test_a_minimum_or_a_switch_it_cannot_read_stops_the_start():
    """SCORE_MIN and VACANCY_CHECK decide what reaches nobody: a value they
    cannot read must not quietly read as some other threshold, or as off."""
    assert config.Config.score_min == 4, "a 4 or a 5 reaches the feed, out of the box"
    assert config.Config.vacancy_check is True, "and vacancies are checked"
    cases = {"SCORE_MIN": (("5", True), ("1", True), (" 3 ", True), ("0", False),
                           ("6", False), ("five", False), ("4.5", False), ("", False)),
             "VACANCY_CHECK": (("1", True), ("0", True), ("", True), ("Off", True),
                               ("true", True), ("maybe", False), ("a", False))}
    for name, values in cases.items():
        try:
            for value, ok in values:
                os.environ[name] = value
                try:
                    config.validate()
                except SystemExit as exc:
                    assert not ok and name in str(exc), (name, value)
                else:
                    assert ok, f"{name}={value!r} must stop the start"
        finally:
            os.environ.pop(name, None)
    assert config._score_min(" 3 ") == 3 and config._score_min("6") == 0


def test_score_is_only_for_the_configured_tiers():
    scored = []

    async def fake_parse(context, candidate, about=""):
        return dict(RUST_JOB, tier="b", reject=None, is_order=True, client="@hr2")

    async def fake_score(payload, text, posted_at=0):
        scored.append(text)
        return {"n": 3, "summary": "", "cases": [], "stale": False}

    async def fake_deliver(order_id, payload, links):
        assert "score" not in payload

    saved = llm.parse, llm.score_order, notify.deliver, cfg.score_tiers
    llm.parse, llm.score_order, notify.deliver = fake_parse, fake_score, fake_deliver
    cfg.score_tiers = frozenset({"a"})
    try:
        asyncio.run(pipeline._handle(post(
            reader.source_key(-1016), "1", "Нужен Rust-разработчик, детали в личку.",
            "https://t.me/c/6/1", "@hr2",
        )))
    finally:
        llm.parse, llm.score_order, notify.deliver, cfg.score_tiers = saved
    assert scored == [], "tier b is outside SCORE_TIERS=a"


def test_score_reads_the_profile_and_distrusts_the_model():
    """What goes over the wire is the profile and the order; what comes back is
    checked wherever it can be, the way stage 2's quote is."""
    seen = {}
    body = {"fit": ["Solidity"], "gaps": [], "stale": False, "summary": "Ядро: <контракты>",
            "cases": ["Стейкинг на EVM", "Выдуманный кейс"], "never": None, "scope": True,
            "budget_usd": 2000, "language": "ru", "score": 5}
    answer = {"json": body}

    class Fake:
        class chat:
            class completions:
                @staticmethod
                async def create(model, messages, **kw):
                    seen.update(model=model, system=messages[0]["content"],
                                user=messages[1]["content"])
                    return type("R", (), {"choices": [type("C", (), {
                        "message": type("M", (), {
                            "content": json.dumps(answer["json"], ensure_ascii=False)})})]})

    team = "<!-- заметка для себя -->\n# Кто мы\nСмарт-контракты на Solidity.\n# Не берём\n- 1С"
    portfolio = ("<!--\n## Пример из комментария\n-->\n"
                 "## Стейкинг на EVM\nСтек: Solidity\n\n## Бот записи\nСтек: aiogram\n")
    clean = dict(SOLIDITY, tier="a", reject=None, budget="2000$")

    def score(order=clean, posted_at=0):
        return asyncio.run(llm.score_order(order, STAKING, posted_at))

    alerts = []

    async def fake_alert(text):
        alerts.append(text)

    orig, orig_alert = llm.client, notify.alert
    llm.client, notify.alert = (lambda *_: Fake), fake_alert
    try:
        with profile_dir(team, portfolio):
            assert profile.cases() == {"Стейкинг на EVM", "Бот записи"}, \
                "a heading inside a comment is not a case"
            assert score(posted_at=int(time.time()) - 2 * 3600) == {
                "n": 5, "fit": ["Solidity"], "gaps": [], "cases": ["Стейкинг на EVM"],
                "stale": False, "held": [], "again": None,
            }, "a case the portfolio does not have is dropped"
            assert seen["model"] == cfg.model_score
            system, user = seen["system"], seen["user"]
            assert "Смарт-контракты на Solidity" in system and "## Бот записи" in system, \
                "the profile reaches the model"
            assert "заметка для себя" not in system, "the comments in it do not"
            assert "order of priority" in system, "a ranked list of what we take breaks ties"
            assert "at least $100" in system and "under $20" in system \
                and "English, Russian, Ukrainian or Czech" in system, \
                "what a 5 needs is what the code holds it to"
            assert "TODAY:" in user and "2 h ago" in user, "the model can tell a stale order"
            assert STAKING in user and "Hardhat" in user, "the client's words and the fields"
            assert "STAGE 2 FLAG" not in user, "a clean order carries no flag"
            score(posted_at=int(time.time()) - 3 * 86400)
            assert "3 days ago" in seen["user"]

            score(dict(SOLIDITY, tier="b", reject="vacancy"))
            assert "own staff" in seen["user"], "what made stage 2 doubt it"
            assert "POSTED: unknown" in seen["user"]
            score(dict(SOLIDITY, tier="b", reject=None))
            assert "names the concrete thing" in seen["user"], "tier b without a reason: no quote"

            body["stale"] = True
            assert score()["n"] == llm.STALE_CAP, "a stale order is capped, whatever the number"
            body["stale"] = "true"
            assert score()["n"] == llm.STALE_CAP, "so is one that says so as a string"
            body.update(stale=False, score="4")
            assert score()["n"] == 4, "a number sent as a string still counts"
            body["score"] = 4.0
            assert score()["n"] == 4, "and so does a whole float"
            for bad in (7, 0, None, "четыре", True, 4.5):
                body["score"] = bad
                assert score() is None, f"{bad!r} is no score"

            body.update(score=4, cases=["## Стейкинг на EVM", "бот ЗАПИСИ", "Стейкинг на EVM"])
            assert score()["cases"] == ["Стейкинг на EVM", "Бот записи"], \
                "a case cited with its hashes or in other case is still that case, once"

            # Valid JSON that is not an object: a bare number, a list. Retried
            # like any non-answer, and in the end no score — never a raise,
            # which in the pipeline would have cost the whole card.
            for not_an_object in (4, [4, 5], "4"):
                answer["json"] = not_an_object
                assert score() is None, f"{not_an_object!r} is no answer"
            answer["json"] = body
            assert alerts, "three calls in a row with no answer is what the admins hear about"

        with profile_dir(team):
            body["score"] = 3
            assert score()["cases"] == [], "no portfolio.md, nothing to cite"
            assert "(empty" in seen["system"]
    finally:
        llm.client, notify.alert = orig, orig_alert
        llm._gates.clear()


def test_score_never_holds_up_the_card():
    async def hang(model, messages, **kw):
        await asyncio.sleep(5)

    class Stuck:
        class chat:
            class completions:
                create = staticmethod(hang)

    orig_client, orig_timeout = llm.client, cfg.score_timeout
    llm.client, cfg.score_timeout = lambda *_: Stuck, 0.05
    try:
        assert asyncio.run(llm.score_order(dict(SOLIDITY, tier="a"), STAKING)) is None
    finally:
        llm.client, cfg.score_timeout = orig_client, orig_timeout
        llm._gates.clear()


def test_scoring_will_not_start_without_a_profile():
    profile.validate()  # off: nothing to check
    saved = cfg.score_tiers
    cfg.score_tiers = frozenset({"a"})
    try:
        with profile_dir("<!-- одни заметки -->"):
            try:
                profile.validate()
            except SystemExit as exc:
                assert "team.md" in str(exc)
            else:
                raise AssertionError("scoring against an empty team.md must stop the start")
        with profile_dir("# Кто мы\nБоты."):
            profile.validate()  # no portfolio yet is a warning, not a stop
        profile.validate()  # the profile shipped in the repo is enough to switch it on
    finally:
        cfg.score_tiers = saved


def test_card_leads_with_the_score():
    score = {"n": 4, "fit": ["наш <стек>"], "gaps": ["нет кейса"], "cases": ["Бот записи"],
             "stale": True}
    card = bot.render(dict(ORDER, score=score), ["https://t.me/chat1/10"])
    first = card.split("\n")[0]
    assert "4/5" in first and "Backend-разработчик" in first and "⏳" in first, \
        "the verdict and what the order is: the line a notification shows"
    assert "✅ наш &lt;стек&gt;\n❌ нет кейса" in card, "the reasons, escaped, a line each"
    assert "📁 Похожий кейс: Бот записи" in card, "a case of ours, not the order's name"
    assert "/5" not in bot.render(ORDER, ["https://t.me/chat1/10"]), "no score, no number"
    old = dict(score, fit=[], gaps=[], summary="Unity — не наше")
    assert "<i>Unity — не наше</i>" in bot.render(dict(ORDER, score=old), []), \
        "a card scored before fit and gaps still says why"
    fresh = dict(score, stale=False)
    doubtful = bot.render(dict(ORDER, tier="b", reject="vacancy", score=fresh), [])
    assert doubtful.index("4/5") < doubtful.index("Спорное")
    assert "⏳" not in doubtful

    saved = cfg.score_tiers
    try:
        cfg.score_tiers = frozenset({"a"})
        assert bot.render(ORDER, []).startswith("⚪ <b>без оценки"), \
            "a scored tier with no score says so"
        cfg.score_tiers = frozenset()
        assert bot.render(ORDER, []).startswith("<b>Backend-разработчик</b>"), \
            "scoring off, nothing to explain"
    finally:
        cfg.score_tiers = saved

    low = bot.render(dict(ORDER, score=dict(score, n=2, stale=False)), ["https://t.me/chat1/10"])
    assert "❌ нет кейса" in low and "@someclient" in low, "a low score still says why, and who"
    assert "FastAPI" not in low and "REST API" not in low, "and nothing else"
    assert bot._quiet(dict(ORDER, score={"n": 2})) and not bot._quiet(dict(ORDER, score={"n": 3}))
    assert not bot._quiet(ORDER), "no score is not a low score"


def test_the_facts_a_5_rests_on_are_checked_not_trusted():
    """Only a 5 reaches the feed, and a 5 is a checklist: a scope, a budget of
    at least $100 that stage 2 found in the text too, a post under a day old, a
    language we read. The model reports each as a field and the code holds the
    number to them; what the team never answers is a 1, whatever it said."""
    body = {}

    async def fake_json_call(model, system, user, **kw):
        return dict(body)

    order = dict(ORDER, tier="a", reject=None, budget="$500")
    fresh = int(time.time()) - 3600

    def score(payload=order, posted_at=fresh, **fields):
        body.clear()
        body.update({"fit": [], "gaps": ["нет кейса"], "cases": [], "never": None, "scope": True,
                     "budget_usd": 500, "language": "en", "stale": False, "score": 5, **fields})
        got = asyncio.run(llm.score_order(payload, "text", posted_at))
        return got["n"], got["held"]

    saved = llm._json_call
    llm._json_call = fake_json_call
    try:
        assert score() == (5, [])
        for language in ("ru", "uk", "cs", "English", " CZ ", "en-US"):
            assert score(language=language) == (5, []), language
        assert score(language="de") == (4, ["язык: de"])
        assert score(language=None) == (4, ["язык: не определён"])
        assert score(scope=False) == (4, ["нет объёма работ"])
        assert score(scope="true") == (5, []) and score(scope=None)[0] == 4
        assert score(budget_usd=None) == (4, ["бюджет не назван"])
        assert score(payload=dict(order, budget=None)) == (4, ["бюджет не назван"]), \
            "a figure stage 2 did not find in the text is a guess"
        assert score(budget_usd=99) == (4, ["бюджет под $100"])
        for figure in ("$1,500", "100", "1 500", "500–1000", "≈ $115"):
            assert score(budget_usd=figure) == (5, []), f"{figure}: written as a model does"
        assert score(budget_usd="договорная") == (4, ["бюджет не назван"])
        assert score(budget_usd=True) == (4, ["бюджет не назван"])
        assert score(posted_at=int(time.time()) - 25 * 3600) == (4, ["пост старше суток"])
        assert score(posted_at=0) == (4, ["время поста неизвестно"])
        held = score(scope=False, budget_usd=None, language="de")
        assert held == (4, ["нет объёма работ", "бюджет не назван", "язык: de"]), \
            "every reason it is not a 5, for the journal"
        assert score(score=3) == (3, []), "the facts only ever hold a number back"

        assert score(never="WordPress") == (1, ["WordPress"])
        for nothing in ("null", "нет", "", None, False, [], {}):
            assert score(never=nothing) == (5, []), f"{nothing!r} is no reason"
        assert score(never=["PHP", "WordPress"]) == (1, ["PHP, WordPress"])
        assert score(posted_at=int(time.time()) - 4 * 86400) == (1, ["старше 3 дней"])
        assert score(payload=dict(order, budget="50 000 ₽")) == (1, ["оплата в рублях"])
        assert score(budget_usd=19) == (1, ["бюджет под $20"])
        assert score(never="телефония", budget_usd=10)[1] == ["телефония", "бюджет под $20"]
        assert score(stale=True)[0] == llm.STALE_CAP, "stale is still capped as it was"

        def again(at=fresh, **fields):
            body.clear()
            body.update({"fit": [], "gaps": [], "cases": [], "never": None, "scope": True,
                         "budget_usd": 500, "language": "en", "stale": False, "score": 5,
                         **fields})
            return asyncio.run(llm.score_order(order, "text", at))["again"]

        assert cfg.score_min == 4
        assert again(budget_usd=None) is None, "a 4 for its budget is delivered: nothing to redo"
        assert again(score=3, budget_usd=None) is None, \
            "hidden by the model's own 3: another copy scores the same"
        assert again(at=int(time.time()) - 4 * 86400) == "age", "a fresh copy may pass"
        cfg.score_min = 5
        try:
            assert again(budget_usd=None) == "copy", "a fuller copy may be the 5"
        finally:
            cfg.score_min = config.Config.score_min
    finally:
        llm._json_call = saved


def _destinations_of(payload: dict) -> list[int]:
    """The chats bot.deliver sends `payload` to, with an orders topic (-1032),
    a vacancies topic (-1034) and a DM (4251) among them."""
    store.add_target(-1032, 5, "Команда / Заказы")
    store.add_target(-1034, 6, "Команда / Вакансии", "vacancies")
    store.add_subscriber(4251)
    chats = []

    async def fake_send(chat_id, thread_id, text, markup=None, silent=False):
        chats.append(chat_id)
        return type("M", (), {"message_id": len(chats)})()

    async def quiet(text):
        pass

    saved = bot._send, bot.alert, cfg.dry_run
    bot._send, bot.alert, cfg.dry_run = fake_send, quiet, False
    try:
        asyncio.run(bot.deliver(10**9 + 30, payload, ["l"]))
    finally:
        bot._send, bot.alert, cfg.dry_run = saved
        store.remove_target(-1032, 5)
        store.remove_target(-1034, 6)
        store.remove_subscriber(4251)
        store.conn().execute("DELETE FROM deliveries WHERE order_id = ?", (10**9 + 30,))
        store.conn().commit()
    return chats


def test_an_order_under_the_minimum_reaches_nobody():
    """An order under SCORE_MIN (4) is stored, counted `hidden` and sent nowhere:
    a verdict, journalled with why, and no draft is paid for it. One the score
    could not be had for goes out to private chats only: never into the team's
    feed unchecked, and never lost."""
    source = reader.source_key(-1031)
    texts = {key: f"Нужен бэкенд: {gibberish(seed)}"
             for key, seed in (("low", 401), ("five", 402), ("lost", 403), ("all", 404),
                               ("four", 405))}
    verdicts = {texts["low"]: 3, texts["five"]: 5, texts["lost"]: None, texts["all"]: 3,
                texts["four"]: 4}
    drafted, sent = [], []

    async def fake_parse(context, candidate, about=""):
        return dict(ORDER, title=candidate[:40], description=candidate, tier="a", reject=None,
                    is_order=True, client=None)

    async def fake_score(payload, text, posted_at=0):
        if (n := verdicts[text]) is None:
            return None
        held = ["бюджет не назван"] if n < 5 else []
        return {"n": n, "fit": [], "gaps": [], "cases": [], "stale": False, "held": held}

    async def fake_draft(payload, text):
        drafted.append(text)
        return "Hi!"

    async def fake_deliver(order_id, payload, links):
        sent.append(payload)

    def run(key):
        asyncio.run(pipeline._handle(Post(
            source=source, external_id=key, text=texts[key], url=f"https://t.me/c/31/{key}",
            created_at=int(time.time()))))

    saved = (llm.parse, llm.score_order, llm.draft_reply, notify.deliver, cfg.score_tiers,
             cfg.reply_tiers, cfg.score_min)
    llm.parse, llm.score_order, llm.draft_reply, notify.deliver = \
        fake_parse, fake_score, fake_draft, fake_deliver
    cfg.score_tiers, cfg.reply_tiers = frozenset({"a", "b"}), frozenset({"a"})
    try:
        for key in ("low", "five", "lost", "four"):
            run(key)
        cfg.score_min = 1
        run("all")
    finally:
        (llm.parse, llm.score_order, llm.draft_reply, notify.deliver, cfg.score_tiers,
         cfg.reply_tiers, cfg.score_min) = saved

    shown = [texts["five"], texts["lost"], texts["four"], texts["all"]]
    assert [p["description"] for p in sent] == shown, \
        "a 5, an order the score missed, a 4 with no budget, and every order with SCORE_MIN=1"
    assert drafted == shown, "no draft for nobody's card"
    low = journalled(source, "low")
    assert low["outcome"] == "hidden" and low["note"] == "оценка 3/5, в ленту идут от 4/5", low
    assert low["score"]["result"]["n"] == 3, "the score it was hidden for is in the journal"
    assert journalled(source, "five")["outcome"] == "order"
    hidden = json.loads(store.get_order(low["order_id"])["payload"])
    assert hidden["hidden"] == low["note"] and "reply" not in hidden, "stored, and marked"
    assert "🙈 <i>Не доставлено: оценка 3/5, в ленту идут от 4/5</i>" in bot.render(hidden, []), \
        "what /last draws says why that card reached nobody"
    counted = store.stats_between(store.day(), store.day())[source]
    assert counted["orders"] == 5 and counted["hidden"] == 1, counted

    saved = cfg.score_tiers
    cfg.score_tiers = frozenset({"a", "b"})
    try:
        assert llm.judged(sent[1]) is None and sent[1]["unjudged"] is True, \
            "the score that failed, written down"
        assert "unjudged" not in sent[0] and "unjudged" not in sent[2]
        chats = _destinations_of(dict(ORDER, tier="a", unjudged=True))
        assert 4251 in chats and -1032 not in chats, "private chats only"
        chats = _destinations_of(dict(ORDER, tier="a"))
        assert -1032 in chats, "a card from before there was a minimum: no flag, as it was"
        chats = _destinations_of(dict(ORDER, tier="a", score={"n": 5}))
        assert 4251 in chats and -1032 in chats, "a 5: the topic and private chats"
        card = bot.render(dict(ORDER, score={"n": 4, "held": ["бюджет не назван"],
                                             "gaps": ["нет кейса", "бюджет не назван"]}), [])
        assert "❌ бюджет не назван, нет кейса" in card, "why it is not a 5 comes first, once"
        assert "в ленту от 4/5" in "".join(bot.status_lines())
        assert "Приходят только заказы на 4/5 и выше:" in bot.help_text(False)
        assert "без звука" not in bot.help_text(False), "a 1 or a 2 never comes at all"
        cfg.score_min = 1
        assert "только в личку" not in bot.help_text(False), "every card goes everywhere"
        cfg.score_min = 5
        assert "Приходят только заказы на 5/5:" in bot.help_text(False)
        cfg.score_min = config.Config.score_min
    finally:
        cfg.score_tiers = saved
    assert llm.judged(dict(ORDER, tier="a")) is True, "scoring off: nothing to hold it to"


def test_a_vacancy_reaches_its_topic_only_remote_ours_and_open_to_us():
    """A staff vacancy is checked against the profile before its card goes out:
    remote, our stack, open to Ukraine and Czechia. The model reports the three
    facts and the code decides. One that fails is stored, counted `hidden` and
    sent nowhere; one that could not be checked goes to private chats only."""
    seen, body = {}, {}

    async def fake_json_call(model, system, user, **kw):
        seen.update(model=model, system=system, user=user)
        return dict(body)

    def check(**fields):
        body.clear()
        body.update({"work": "remote", "closed": None, "our_stack": True, "fit": ["Python"],
                     "gaps": [], **fields})
        return asyncio.run(llm.check_vacancy(dict(ORDER, tier="v", reject="vacancy"),
                                             "Hiring a Python dev, fully remote"))

    saved = llm._json_call
    llm._json_call = fake_json_call
    try:
        assert check() == {"ok": True, "work": "remote", "held": [], "fit": ["Python"],
                           "gaps": []}
        assert seen["model"] == cfg.model_score and "fully remote" in seen["user"]
        assert "never held against it" in seen["system"], "a hire is what we replace"
        assert "Не берём" in seen["system"] and "W-2" in seen["system"], "the profile is read"
        assert check(work="hybrid")["held"] == ["гибрид"]
        assert check(work="Office")["held"] == ["офис"]
        for vague in ("unknown", None, "remote-first?"):
            assert check(work=vague)["held"] == ["удалёнка не указана"], vague
        assert check(closed="только США, W-2")["held"] == ["только США, W-2"]
        assert check(closed="null")["ok"] and check(our_stack="true")["ok"]
        assert check(our_stack=False)["held"] == ["не наш стек"]
        assert not check(our_stack=None)["ok"], "no answer is not a yes"
        assert check(work="office", our_stack=False)["held"] == ["офис", "не наш стек"]
    finally:
        llm._json_call = saved

    source = reader.source_key(-1033)
    texts = {key: f"Ищем в штат: {gibberish(seed)}"
             for key, seed in (("fits", 411), ("office", 412), ("unchecked", 413))}
    checks = {texts["fits"]: {"ok": True, "work": "remote", "held": [], "fit": [], "gaps": []},
              texts["office"]: {"ok": False, "work": "office", "held": ["офис", "не наш стек"],
                                "fit": [], "gaps": []},
              texts["unchecked"]: None}
    sent = []

    async def fake_parse(context, candidate, about=""):
        return dict(ORDER, title=candidate[:40], description=candidate, tier="v",
                    reject="vacancy", is_order=True, client=None)

    async def fake_check(payload, text):
        return checks[text]

    async def never(*a, **kw):
        raise AssertionError("a vacancy gets no score and no draft")

    async def fake_deliver(order_id, payload, links):
        sent.append(payload)

    saved = (llm.parse, llm.check_vacancy, llm.score_order, llm.draft_reply, notify.deliver,
             cfg.vacancy_check)
    llm.parse, llm.check_vacancy, llm.score_order, llm.draft_reply, notify.deliver = \
        fake_parse, fake_check, never, never, fake_deliver
    cfg.vacancy_check = True
    try:
        for key in texts:
            asyncio.run(pipeline._handle(post(source, key, texts[key], f"https://t.me/c/33/{key}")))
        assert [p["description"] for p in sent] == [texts["fits"], texts["unchecked"]]
        office = journalled(source, "office")
        assert office["outcome"] == "hidden" and office["note"] == "офис, не наш стек", office
        counted = store.stats_between(store.day(), store.day())[source]
        assert counted["vacancies"] == 3 and counted["hidden"] == 1, counted

        assert sent[1]["unjudged"] is True and "unjudged" not in sent[0]
        unchecked = dict(ORDER, title="Go-разработчик", tier="v", reject="vacancy",
                         unjudged=True)
        assert bot.render(unchecked, []).startswith("💼 <b>Вакансия · без проверки · Go-"), \
            "a vacancy nobody checked says so"
        before = dict(unchecked)
        del before["unjudged"]
        assert bot.render(before, []).startswith("💼 <b>Вакансия · Go-разработчик</b>"), \
            "a vacancy delivered before there was a check is redrawn as it was"
        chats = _destinations_of(before)
        assert -1034 in chats and 4251 not in chats, "and is finished to its topic"
        chats = _destinations_of(unchecked)
        assert 4251 in chats and -1034 not in chats, "and goes to private chats only"
        fits = dict(before, check=checks[texts["fits"]])
        assert bot.render(fits, []).startswith("💼 <b>Вакансия · Go-разработчик</b>")
        chats = _destinations_of(fits)
        assert -1034 in chats and 4251 not in chats, "a checked one: its topic, as before"
        assert "удалёнка, наш стек" in "".join(bot.status_lines())
    finally:
        (llm.parse, llm.check_vacancy, llm.score_order, llm.draft_reply, notify.deliver,
         cfg.vacancy_check) = saved
    assert llm.judged(dict(ORDER, tier="v")) is True, "the check off: delivered unchecked"
    assert "проверка вакансий: выключена" in "".join(bot.status_lines())


def test_budgets_and_nothings_are_read_the_way_a_model_writes_them():
    """A "$5k" is five thousand, not five, and "ничего" is no reason: read the
    other way, a real order scored 1 and was hidden, and a remote vacancy with
    no restrictions was held back for "нет ограничений"."""
    for figure, usd in (("$5k", 5000), ("5K", 5000), ("2.5k", 2500), ("€1.500", 1500),
                        ("1.500 $", 1500), ("1,500.50", 1500.5), ("1.500,50", 1500.5),
                        ("$100.000", 100000), ("2,5", 2.5), ("15 тыс", 15000), (750, 750),
                        ("договорная", None), (-5, None)):
        assert llm._usd(figure) == usd, (figure, llm._usd(figure))
    for nothing in ("ничего", "отсутствует", "no", "N/A", "None.", "нет.", "«нет»",
                    "нет ограничений", "Без ограничений"):
        assert llm._said(nothing) == "", nothing
    assert llm._said("no task, DM me") == "no task, DM me", "a reason that starts with no"
    held = llm._held({"scope": True, "budget_usd": 0, "language": "en"}, {"budget": None},
                     int(time.time()) - 60, time.time())
    assert held == (4, ["бюджет не назван"], "copy"), \
        "a 0 the model wrote for no amount is no budget under the floor"


def test_a_repost_of_an_order_hidden_for_what_its_copy_lacked_is_read_again():
    """An order hidden for its age, or for a budget or a scope its post did not
    state, is no fold target: the client's fresh copy, or the reworded one that
    adds the budget, is read on its own and may be the 5. One hidden for what
    the order is folds like any other repost."""
    now = time.time()

    def held(age, **fields):
        data = {"scope": True, "budget_usd": 500, "language": "en", **fields}
        return llm._held(data, {"budget": "$500"}, int(now - age), now)[2]

    assert held(60) is None, "nothing held it back"
    assert held(30 * 3600) == held(4 * 86400) == "age"
    assert held(60, scope=False) == held(30 * 3600, budget_usd=50) == "copy"
    assert held(30 * 3600, never="WordPress") is None
    assert held(60, language="de") is None and held(4 * 86400, scope=False, language="de") is None

    source = reader.source_key(-1035)
    texts = {"late": f"Нужен бэкенд: {gibberish(421)}", "bare": f"Нужен бэкенд: {gibberish(422)}",
             "never": f"Нужен бэкенд: {gibberish(423)}"}
    reworded = texts["bare"] + " Бюджет 1500$."
    scores = {"late": (4, ["пост старше суток"], "age"), "bare": (4, ["бюджет не назван"], "copy"),
              "never": (1, ["WordPress"], None), "fresh": (5, [], None), "budget": (5, [], None)}
    sent = []

    async def fake_parse(context, candidate, about=""):
        # The budget is the one thing the reworded copy adds: the fields dedup
        # reads are the same, so the fuzzy pass would fold it at 1.0.
        return dict(ORDER, title="Бэкенд", description=candidate.split(" Бюджет")[0],
                    tier="a", reject=None, is_order=True, client="@same")

    async def fake_score(payload, text, posted_at=0):
        n, why, again = scores[current[0]]
        return {"n": n, "fit": [], "gaps": [], "cases": [], "stale": False, "held": why,
                "again": again}

    async def fake_deliver(order_id, payload, links):
        sent.append((current[0], order_id))

    async def fake_refresh(order_id, payload, links):
        pass

    current = [""]

    def run(key, external_id, text):
        current[0] = key
        asyncio.run(pipeline._handle(post(source, external_id, text,
                                          f"https://t.me/c/35/{external_id}")))

    # Only a 5 passing, as the copy's own facts — its age, its budget — can
    # hide it then; at the default 4 they cap it at the minimum, not under.
    saved = (llm.parse, llm.score_order, notify.deliver, notify.refresh, cfg.score_tiers,
             cfg.score_min)
    llm.parse, llm.score_order, notify.deliver, notify.refresh = \
        fake_parse, fake_score, fake_deliver, fake_refresh
    cfg.score_tiers, cfg.score_min = frozenset({"a"}), 5
    try:
        run("late", "1", texts["late"])
        run("fresh", "2", texts["late"])
        run("bare", "3", texts["bare"])
        run("budget", "4", reworded)
        run("never", "5", texts["never"])
        run("never", "6", texts["never"])
    finally:
        (llm.parse, llm.score_order, notify.deliver, notify.refresh, cfg.score_tiers,
         cfg.score_min) = saved
    assert [key for key, _ in sent] == ["fresh", "budget"], sent
    assert journalled(source, "2")["outcome"] == "order", "the fresh copy was read, not folded"
    assert journalled(source, "4")["outcome"] == "order", "and so was the one with a budget"
    assert journalled(source, "6")["outcome"] == "dup", "a WordPress order stays one order"


def test_a_card_nobody_could_score_that_reaches_nobody_is_counted_and_said():
    """With the score down a card goes to private chats only. With nobody there
    it reached nobody — before, it would have reached the topic — so it is
    counted `failed` and the admins hear it, once a day."""
    store.add_target(-1036, 2, "Команда / Заказы")
    told, sent = [], []

    async def fake_send(chat_id, thread_id, text, markup=None, silent=False):
        sent.append(chat_id)
        return type("M", (), {"message_id": 1})()

    async def catch(text):
        told.append(text)

    source = "telegram:-1036"
    saved = bot._send, bot.alert, cfg.dry_run, store.list_subscribers, bot._unbound_told
    bot._send, bot.alert, cfg.dry_run, bot._unbound_told = fake_send, catch, False, {}
    store.list_subscribers = list
    try:
        for n in (1, 2):
            asyncio.run(bot.deliver(10**9 + 40 + n, dict(ORDER, tier="a", unjudged=True,
                                                         source=source), ["l"]))
        asyncio.run(bot.deliver(10**9 + 43, dict(ORDER, tier="b", unjudged=True, source=source),
                                ["l"]))
    finally:
        bot._send, bot.alert, cfg.dry_run, store.list_subscribers, bot._unbound_told = saved
        store.remove_target(-1036, 2)
    assert sent == [], "never the topic"
    assert len(told) == 1 and "/start" in told[0], told
    counted = store.stats_between(store.day(), store.day())[source]
    assert counted["failed"] == 2, "tier b never reached a topic: no loss of this one's making"


def test_a_replayed_capture_is_scored_as_it_would_have_been_read():
    body = {"fit": [], "gaps": [], "cases": [], "never": None, "scope": True,
            "budget_usd": 500, "language": "en", "stale": False, "score": 5}

    async def fake_json_call(model, system, user, **kw):
        assert "(0 h ago)" in user, user
        return dict(body)

    saved = llm._json_call, llm.READ_AFTER
    llm._json_call, llm.READ_AFTER = fake_json_call, 600
    try:
        got = asyncio.run(llm.score_order(dict(ORDER, budget="$500"), "text",
                                          int(time.time()) - 30 * 86400))
    finally:
        llm._json_call, llm.READ_AFTER = saved
    assert got["n"] == 5 and got["held"] == [], "a month-old capture is not a month old"


def test_a_score_model_that_is_down_says_where_the_cards_go():
    saved = cfg.model_score
    cfg.model_score = "score-model"
    try:
        text = llm._what_waits(llm._Gate("score-model"), "score-model")
        assert "только в личку" in text, text
    finally:
        cfg.model_score = saved
        llm._gates.clear()
