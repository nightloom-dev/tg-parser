"""Stages 1 and 2, and a provider that is down.

Run through test_pipeline.py at the repo root.
"""

import asyncio
import contextlib
import email.utils
import json
import time

import httpx2
import openai

from src.tgparser.core import llm, notify, pipeline, store
from src.tgparser.core.config import cfg
from src.tgparser.delivery import telegram as bot
from src.tgparser.sources.mail import adapter as mail
from src.tgparser.sources.telegram import adapter as reader
from tests.helpers import (
    ORDER,
    REAL,
    answered,
    api_error,
    journalled,
    moderated,
    patched,
    paused,
    post,
    provider,
)
from tests.test_llm_chain import CHAIN, FREE, chain_of

# The two shapes that used to slip through: an ad with no code in it at all, and
# a roundup where one entry happens to name a dev-adjacent role.
BLAST = """Специалист по WhatsApp-рассылкам
1 месяц стажировочный - зп 60 тыс + премии от 10 тыс.
Ищется специалист в команду для долгосрочной WhatsApp-рассылки."""


def test_tier_needs_a_quote_from_the_text():
    """A card only reaches the clean feed if the model can cite the task."""
    quoted = {"reject": None, "evidence": "телеграм-бот на python с оплатой через юкассу"}
    assert llm.tier(quoted, REAL) == "a"

    # Nothing buildable to cite: the model either invents a quote or returns none.
    assert llm.tier({"reject": None, "evidence": None}, BLAST) == "b"
    assert llm.tier({"reject": None, "evidence": "разработка бота"}, BLAST) == "b", \
        "a quote that is not in the message must not pass"

    # Whitespace and case differ between the message and the quote all the time.
    assert llm.tier({"reject": None, "evidence": "Телеграм-бот   НА Python"}, REAL) == "a"
    # So does punctuation: a model copies "телеграм-бот" with a non-breaking
    # hyphen, or drops the markdown around a phrase. The words are still there.
    assert llm.tier({"reject": None, "evidence": "**телеграм‑бот на python**"}, REAL) == "a"

    # A stated reason outranks any quote — that is the digest case.
    assert llm.tier({"reject": "digest", "evidence": "веб-дизайнер"}, REAL) == "b"
    assert llm.tier({"reject": "digest", "section": "vacancy"}, REAL) == "b", \
        "a digest of vacancies is a digest"
    assert llm.tier({"reject": None, "section": "vacancy", "evidence": None}, REAL) == "v", \
        "a vacancy is a section of its own, quote or not"
    listing = "Video Editor (Freelance)\nNorthwind Studios\nLos Angeles, California"
    assert llm.tier({"reject": None, "evidence": None}, listing, title_only=True) == "a", \
        "a listing that is only a title has no quote to give but its role"
    assert llm.tier({"reject": None, "evidence": None}, listing) == "b"
    assert llm.tier({"reject": "ad", "evidence": None}, listing, title_only=True) == "b", \
        "a reason still turns it away"
    assert llm.tier(
        {"reject": "nonsense", "evidence": "телеграм-бот на python"}, REAL
    ) == "b", "a reason the code does not know is a reason all the same"


def test_stage_2_says_a_job_board_s_single_opening_is_no_ad():
    """A board's post of one real vacancy ends with the board's own line —
    «Register for free at … for more remote opportunities» — and
    minimax-m3.1-flash read that line as the ad: 51 of the 61 r/remotearmy
    posts of a week it was given, real openings with an employer and a salary,
    turned away. The reason's own words in the prompt now say the opening is
    what is judged."""
    start = llm.PARSE_PROMPT.index('"ad"')
    ad = llm.PARSE_PROMPT[start:llm.PARSE_PROMPT.index('"self_promo"', start)]
    assert "job board's post of one opening" in ad and "not the board's line" in ad, ad


def test_a_quote_with_other_word_endings_is_still_a_quote():
    """Models quote a Russian or Ukrainian phrase in the nominative — «проработка
    материалов» out of «на проработку материалов» — and the exact check sent
    real orders to tier B, which reaches nobody: five design and video orders
    in a week of the team's chats."""
    ru = "Нужен дизайнер на проработку материалов для репетитора по химии"
    assert llm.tier({"reject": None, "evidence": "проработка материалов для репетитора по химии"},
                    ru) == "a"
    ua = "Порекомендуйте гарного спеціаліста по створенню AI мультиків с озвучкою"
    assert llm.tier({"reject": None, "evidence": "спеціаліста по створенню AI мультиків з озвучкою"},
                    ua) == "a", "a two-letter word, «з» for «с», is no different task"
    # Still the post's own words in the post's order: a task it does not name,
    # or its words shuffled into another phrase, is no quote.
    assert llm.tier({"reject": None, "evidence": "разработка материалов"}, ru) == "b"
    assert llm.tier({"reject": None, "evidence": "материалов проработку"}, ru) == "b"


def test_where_a_post_was_made_is_no_evidence_it_is_an_order():
    """Every post from a board carries the board's line, and "n8n work" is in
    all of them. Quoted as evidence it passed the tier-A check on anything,
    so the model is shown it and the check is not."""
    sent = []

    async def fake_json_call(model, system, user, check=None):
        sent.append(user)
        return {"is_order": True, "reject": None, "evidence": "hire for n8n work",
                "stack": {"backend": ["Django"]}, "red_flags": "срок вчера"}

    saved = llm._json_call, cfg.context_size
    llm._json_call = fake_json_call
    try:
        about = mail.FORUMS[0].about
        assert "hire for n8n work" in about, "the quote below really is the board's line"
        data = asyncio.run(llm.parse((), "Need help with my business, DM me", about))
        assert sent[0].startswith(f"POSTED IN: {about}\n\n"), "the model is told where"
        assert data["tier"] == "b", "and a quote of it is not a quote of the order"
        assert data["red_flags"] == ["срок вчера"] and len(data["stack"]) == 1, \
            "lists of strings from here on, or the card raises on every retry"
        bot.render(data, [])

        cfg.context_size = 0
        asyncio.run(llm.parse(("earlier message",), "Нужен бот на aiogram"))
        assert "earlier message" not in sent[1], "CONTEXT_SIZE=0 is none, not all of it"
        assert "POSTED IN" not in sent[1], "nothing to say where, nothing said"
    finally:
        llm._json_call, cfg.context_size = saved


def test_a_reason_outweighs_is_order_false():
    """The prompt keeps is_order true for anything that fails the criteria, so
    a model that answers false and a reason at once has still named one. Read
    as "no offer of work at all", a post turned away so would not be counted
    for its reason. A section alone is no such word: every answer has one, a
    CV's too."""
    answer = {}

    async def fake_json_call(model, system, user, check=None):
        return dict(answer)

    def parsed(**fields) -> dict | None:
        answer.clear()
        answer.update(fields)
        return asyncio.run(llm.parse((), "Tech Lead, process automation\nAcme\nRemote"))

    saved = llm._json_call
    llm._json_call = fake_json_call
    try:
        vacancy = parsed(is_order=False, reject="vacancy", title="Техлид по автоматизации")
        assert vacancy is not None and vacancy["tier"] == "v", \
            "a vacancy named as a reason, the way the prompt used to ask, is a vacancy"
        assert vacancy["section"] == "vacancy" and vacancy["reject"] is None, vacancy
        assert pipeline.stage_2_outcome(vacancy) == ("order", None)
        assert pipeline.stage_2_outcome(parsed(is_order="false", reject="digest")) == \
            ("rejected", "digest"), "turned away for its reason, not as no offer of work"
        assert pipeline.stage_2_outcome(parsed(is_order=True, reject="not_dev")) == \
            ("rejected", "not_niche"), "the old name of the reason is still that reason"
        assert parsed(is_order=False, reject=None) is None
        assert parsed(is_order=False, reject=None, section="vacancy") is None, \
            "a section is no reason: a job seeker's CV is about a job too"
        assert pipeline.stage_2_outcome(parsed(is_order=False, reject="Spam")) == \
            ("rejected", "unknown"), "a reason it does not know is a reason all the same"
        assert parsed(is_order=False, reject=None, evidence="process automation") is None, \
            "a quote is no reason: a question names the technology it asks about too"
    finally:
        llm._json_call = saved


def test_a_reason_spelled_another_way_is_never_an_order():
    """A model that writes a reason with a capital, a hyphen, a space or as a
    list still named it; one that names a reason the code does not know still
    turned the post away. Read as no reason at all, a self-promotion with a
    verbatim quote of its own went out as a clean order to every user of its
    niche, and the journal showed the answer as the code had rewritten it."""
    text = "Делаю сайты на Tilda под ключ, от 15 000 ₽. Портфолио в профиле, пишите в лс!"
    base = {"is_order": True, "section": "order", "reject": None,
            "evidence": "Делаю сайты на Tilda под ключ", "niches": {"dev": ["cms"]},
            "title": "Сайт на Tilda", "stack": ["Tilda"], "budget": "от 15 000 ₽",
            "description": "Сайты на Tilda.", "red_flags": [], "client": None}

    def read(**over) -> tuple[dict | None, dict]:
        answer = dict(base, **over)

        async def create(**kw):
            return answered(json.dumps(answer, ensure_ascii=False))

        async def go():
            llm.last_answer.set(None)
            payload = await llm.parse((), text)
            return payload, llm.last_answer.get()

        with provider(create):
            return asyncio.run(go())

    def outcome(**over) -> tuple[str, str | None]:
        return pipeline.stage_2_outcome(read(**over)[0])

    assert outcome() == ("order", None), "the answer as asked for is an order"
    for spelled in ("Self_promo", "self-promo", "self promo", " SELF_PROMO ", ["self_promo"],
                    ["self_promo", "ad"], [None, "", "self_promo"]):
        assert outcome(reject=spelled) == ("rejected", "self_promo"), spelled
    assert outcome(reject="Not-Dev") == ("rejected", "not_niche"), "an old name, spelled anyhow"
    assert outcome(reject="spam") == ("rejected", "unknown"), "a reason it does not know"
    assert outcome(reject="self_promo (portfolio post)") == ("rejected", "self_promo")
    for odd in (True, 1, {"reason": "self_promo"}, [{"reason": "ad"}], "!!!"):
        assert outcome(reject=odd) == ("rejected", "unknown"), odd
    assert outcome(reject="spam", is_order=False) == ("rejected", "unknown"), \
        "a reason it does not know outweighs is_order false as a known one does"
    for nothing in ("", "null", "None", [], False):
        assert outcome(reject=nothing) == ("order", None), f"{nothing!r} is no reason"

    for spelled in ("Vacancy", " vacancy ", "ВАКАНСИЯ", ["vacancy"]):
        payload = read(section=spelled, evidence=None)[0]
        assert payload["section"] == "vacancy" and payload["tier"] == "v", (spelled, payload)
    assert read(section="Заказ")[0]["section"] == "order"
    vacancy = read(reject="Vacancy", is_order=False)[0]
    assert vacancy["section"] == "vacancy" and vacancy["reject"] is None, \
        "a vacancy named as a reason, the old way, in capitals"
    assert read(is_order="TRUE")[0]["tier"] == "a", "true in capitals is still true"

    payload, said = read(reject="self-promo", section="Vacancy", stack={"a": 1})
    assert payload["reject"] == "self_promo" and said["data"] is payload
    assert said["raw"]["reject"] == "self-promo" and said["raw"]["section"] == "Vacancy" \
        and said["raw"]["stack"] == {"a": 1}, "what the model wrote, as it wrote it"

    # Through the pipeline: nothing is sent, the counter names the reason,
    # and the journal keeps both the answer as read and as written.
    sent, chat = [], reader.source_key(-1005)

    async def fake_publish(payload, post, text_hash):
        sent.append(payload)

    async def create(**kw):
        user = kw["messages"][1]["content"]
        reject = "spam" if "спам" in user else "Self-Promo"
        return answered(json.dumps(dict(base, reject=reject), ensure_ascii=False))

    saved = pipeline._publish
    pipeline._publish = fake_publish
    try:
        with provider(create):
            for key, words in (("promo", text), ("spam", "спам " + text)):
                asyncio.run(pipeline._handle(post(chat, f"r001-{key}", words, f"l-{key}")))
    finally:
        pipeline._publish = saved
    assert sent == [], sent
    row = journalled(chat, "r001-promo")
    assert (row["outcome"], row["reason"]) == ("rejected", "self_promo"), row
    assert row["stage2"]["answer"]["reject"] == "self_promo"
    assert row["stage2"]["raw"]["reject"] == "Self-Promo", row["stage2"]
    row = journalled(chat, "r001-spam")
    assert row["reason"] == "unknown" and row["stage2"]["raw"]["reject"] == "spam", row
    today = store.day()
    assert store.stats_between(today, today)[chat].get("rej:unknown") == 1


def test_stage_2_reads_a_verdict_in_the_shapes_it_always_took():
    """Reading a reason in any spelling must not turn away what a model means
    as no reason, nor take the verdict from an answer the code used to read:
    is_order written 1 or "yes" is true, and a reason written "n/a", "-" or 0
    is none. Read as no verdict, every post such a model answered was set
    aside, cost a paid call, and three of them set the model aside as down;
    read as a reason, a clean order was turned away."""
    text = "Нужен лендинг на Tilda для кофейни, бюджет 300$"
    base = {"is_order": True, "section": "order", "reject": None,
            "evidence": "лендинг на Tilda", "niches": {"dev": ["cms"]},
            "title": "Лендинг на Tilda", "description": "Лендинг для кофейни."}
    calls = []

    def outcome(**over) -> tuple[str, str | None] | str:
        answer = dict(base, **over)
        calls.clear()

        async def create(**kw):
            calls.append(1)
            return answered(json.dumps(answer, ensure_ascii=False))

        with provider(create):
            try:
                payload = asyncio.run(llm.parse((), text))
            except Exception as exc:
                return f"no verdict: {type(exc).__name__}"
        return pipeline.stage_2_outcome(payload)

    for yes in (1, 1.0, "1", "True", "yes", "Yes", "да"):
        assert outcome(is_order=yes) == ("order", None), yes
        assert calls == [1], (yes, "one call, as for true")
    for no in (0, 0.0, "0", "False", "no", "нет"):
        assert outcome(is_order=no) == ("not_order", None), no
    for neither in (2, -1, "maybe", None, [True]):
        assert outcome(is_order=neither).startswith("no verdict"), neither

    for nothing in ("n/a", "N/A", "na", "-", "—", "no", "No", "нет", "none", "None",
                    "null", "none of the above", "", " ", 0, False, None, [], ["n/a"]):
        assert outcome(reject=nothing) == ("order", None), f"{nothing!r} is no reason"
    for odd in (True, 1, {"reason": "ad"}):
        assert outcome(reject=odd) == ("rejected", "unknown"), odd
    assert outcome(reject="spam")[0] == "rejected", "a word it does not know still turns it away"
    assert outcome(reject="no_pay") == ("rejected", "no_pay"), "no_pay is no 'no'"

    # A free model that writes 1 for true, in front of a paid one: it answers
    # every post itself, and nobody is set aside.
    links = []

    async def create(link, **kw):
        links.append(link)
        return answered(json.dumps(dict(base, is_order=1 if link == FREE else True)))

    saved = cfg.model_smart
    cfg.model_smart = CHAIN
    try:
        with chain_of(create) as alerts:
            async def go():
                return [await llm.parse((), f"{text} #{i}") for i in range(4)]

            verdicts = asyncio.run(go())
            assert [pipeline.stage_2_outcome(v) for v in verdicts] == [("order", None)] * 4
            assert links == [FREE] * 4, links
            assert paused() == [] and not alerts, (paused(), alerts)
    finally:
        cfg.model_smart = saved


def test_a_reason_written_as_a_sentence_is_no_counter_of_its_own():
    """A reason a model explains is counted under the reason it starts with,
    and any other word under the one name for a reason the code does not
    know: a counter per wording would fill /stats with sentences and hide
    which reason it was. The words stay in the journal, as written."""
    text = "Делаю сайты на Tilda под ключ, пишите в лс!"
    base = {"is_order": True, "section": "order", "evidence": "сайты на Tilda",
            "niches": {"dev": ["cms"]}, "title": "Сайт на Tilda", "description": "Сайты."}
    chat = reader.source_key(-1006)
    said = {
        "self_promo because the author advertises a portfolio": "self_promo",
        "Self-Promo: a designer's portfolio": "self_promo",
        "ad for a course": "ad",
        "no_pay - a free test task": "no_pay",
        "Not-Dev, it is a marketing job": "not_niche",
        "this is an advertisement of a design course": "unknown",
        "advertisement": "unknown",
        "spam": "unknown",
        "adult content": "unknown",
    }

    async def create(**kw):
        user = kw["messages"][1]["content"]
        reject = next(words for i, words in enumerate(said) if f"#{i}." in user)
        return answered(json.dumps(dict(base, reject=reject), ensure_ascii=False))

    saved = pipeline._publish
    pipeline._publish = lambda *a: (_ for _ in ()).throw(AssertionError("sent"))
    try:
        with provider(create):
            for i in range(len(said)):
                asyncio.run(pipeline._handle(post(chat, f"i1005-{i}", f"#{i}. {text}", "l")))
    finally:
        pipeline._publish = saved
    for i, (words, reason) in enumerate(said.items()):
        row = journalled(chat, f"i1005-{i}")
        assert (row["outcome"], row["reason"]) == ("rejected", reason), (words, row["reason"])
        assert row["stage2"]["raw"]["reject"] == words, "the model's words, in the journal"
    today = store.day()
    counted = {k: n for k, n in store.stats_between(today, today)[chat].items()
               if k.startswith("rej:")}
    assert counted == {"rej:self_promo": 2, "rej:ad": 1, "rej:no_pay": 1, "rej:not_niche": 1,
                       "rej:unknown": 4}, counted


def test_junk_is_never_delivered():
    """Every reason stage 2 gives is counted and never sent anywhere. A
    doubtful card is left only for an order with no quote; a vacancy goes on,
    to the vacancies' own section."""
    sent = []
    orig_parse, orig_publish = llm.parse, pipeline._publish

    async def fake_parse(context, candidate, about="", title_only=False):
        reason = candidate.removeprefix("причина:").strip() or None
        if reason == "vacancy":
            return dict(ORDER, tier="v", reject=None, section="vacancy", is_order=True)
        return dict(ORDER, tier="b", reject=reason, is_order=True)

    async def fake_publish(payload, post, text_hash):
        sent.append(payload.get("section") or payload["reject"])

    llm.parse, pipeline._publish = fake_parse, fake_publish
    try:
        for reason in (*llm.REJECT_REASONS, "vacancy", None):
            # A real text, because dedup now hashes it before anything else runs.
            asyncio.run(pipeline._handle(
                post(reader.source_key(-1009), f"r{reason}", f"причина:{reason or ''}", "l")
            ))
    finally:
        llm.parse, pipeline._publish = orig_parse, orig_publish

    assert sent == ["vacancy", None], f"only a vacancy and an unquoted order pass, got {sent}"


def test_stage_2_cannot_write_what_is_ours_to_write():
    """A key stage 2's answer brings under the name of one the pipeline sets
    would route the card: "hidden" marks a card as one nobody was sent."""
    answer = {}

    async def fake_json_call(model, system, user, **kw):
        return dict(answer)

    saved = llm._json_call
    llm._json_call = fake_json_call
    try:
        answer.update(is_order=True, reject="vacancy", title="Go-разработчик",
                      hidden="x")
        data = asyncio.run(llm.parse((), "Hiring a Go developer, on-site in Berlin"))
    finally:
        llm._json_call = saved
    assert "hidden" not in data, data


def test_stage_2_writes_the_card_in_english_too_and_only_text_is_kept():
    """A card is drawn in its reader's language out of one reading of the
    post: the prompt asks for each of the card's words in English beside the
    Russian, and what comes back in place of a text is no text."""
    for key in llm.WRITTEN:
        assert f'"{key}{llm.ENGLISH}":' in llm.PARSE_PROMPT, f"the prompt asks for {key}_en"
    answer = {"is_order": True, "reject": None, "section": "order", "niches": {"dev": ["bots"]},
              "title": "Бот для магазина", "title_en": "  A bot   for a shop ",
              "description": "Сделать бота.", "description_en": {"text": "Build a bot."},
              "budget": "$300", "budget_en": True,
              "red_flags": ["нет ТЗ"], "red_flags_en": "no spec"}

    async def fake_json_call(model, system, user, **kw):
        return dict(answer)

    with patched(llm, "_json_call", fake_json_call):
        data = asyncio.run(llm.parse((), "Нужен бот для магазина, $300"))
    assert data["title_en"] == "A bot for a shop", "spaces collapsed, as the title's"
    assert data["description_en"] is None and data["budget_en"] is None, \
        "an object or a flag is no text: the card keeps the Russian"
    assert data["red_flags_en"] == ["no spec"], "a list of strings, like red_flags"
    for junk, kept in ((True, []), ({"a": 1}, []), (["late pay", {"b": 2}, None], ["late pay"])):
        answer["red_flags_en"] = junk
        with patched(llm, "_json_call", fake_json_call):
            got = asyncio.run(llm.parse((), "Нужен бот для магазина, $300"))["red_flags_en"]
        assert got == kept, (junk, got)


def test_llm_alerts_after_repeated_failures():
    """A dead provider must reach the admins, once, and again only after the
    cooldown — not on every request for six hours."""
    sent = []
    orig_alert, orig_client = notify.alert, llm.client
    llm._gates.clear()

    async def fake_alert(text):
        sent.append(text)

    class Boom:
        class chat:
            class completions:
                @staticmethod
                async def create(**kw):
                    raise RuntimeError("401 subscription expired")

    notify.alert, llm.client = fake_alert, lambda *_: Boom
    try:
        async def run():
            for _ in range(6):
                try:
                    await llm._json_call("m", "s", "u")
                except RuntimeError:
                    pass
            assert len(sent) == 1, f"one alert per outage window, got {len(sent)}"
            assert "401 subscription expired" in sent[0]

            # Cooldown elapsed: the outage is still on, so remind them.
            llm._gate("m").alerted_at -= llm.cfg.llm_alert_every
            try:
                await llm._json_call("m", "s", "u")
            except RuntimeError:
                pass
            assert len(sent) == 2, "a lasting outage is re-reported after the cooldown"

        asyncio.run(run())
        assert llm._gate("m").fails == 7

        # And recovery closes the loop.
        class Fine:
            class chat:
                class completions:
                    @staticmethod
                    async def create(**kw):
                        return type("R", (), {"choices": [type("C", (), {
                            "message": type("M", (), {"content": '{"ids": []}'})})]})
        llm.client = lambda *_: Fine
        assert asyncio.run(llm._json_call("m", "s", "u")) == {"ids": []}
        assert llm._gate("m").fails == 0 and llm._gate("m").alerted_at is None
        assert len(sent) == 3 and "снова" in sent[2]
    finally:
        notify.alert, llm.client = orig_alert, orig_client
        llm._gates.clear()


def test_a_stray_model_costs_a_retry_not_the_batch():
    """`openrouter/free` is a different model every call, and some of them are
    not chat models at all — a content-safety classifier answers "User Safety:
    safe" to any prompt. That used to send the whole batch past stage 1."""
    replies = ["User Safety: safe", "```json\n{\"ids\": [1]}\n```"]
    calls = []
    orig_alert, orig_client = bot.alert, llm.client
    llm._gates.clear()

    async def fake_alert(text):
        pass

    def answering(queue):
        class Fake:
            class chat:
                class completions:
                    @staticmethod
                    async def create(**kw):
                        calls.append(kw["model"])
                        content = queue.pop(0)
                        return type("R", (), {"choices": [type("C", (), {
                            "message": type("M", (), {"content": content})})]})
        return Fake

    bot.alert = fake_alert
    try:
        llm.client = lambda *_: answering(replies)
        assert asyncio.run(llm.classify(["чат", "ищу разработчика"])) == [False, True]
        assert len(calls) == 2, "the unusable answer is retried, not swallowed"
        assert llm._gate(cfg.model_cheap).fails == 0, "a retry that worked is not an outage"

        # Fenced or prefixed, the object still gets dug out without a second call.
        llm.client = lambda *_: answering(['Here you go:\n{"ids": [0]}'])
        assert asyncio.run(llm.classify(["ищу бота"])) == [True]

        # And when nothing parses, the old promise holds: recall over precision.
        llm.client = lambda *_: answering(["nope"] * llm._JSON_ATTEMPTS)
        assert asyncio.run(llm.classify(["a", "b"])) == [True, True]
    finally:
        bot.alert, llm.client = orig_alert, orig_client
        llm._gates.clear()


def daily_limit(reset_in: float) -> openai.RateLimitError:
    """Last night's error, word for word where it matters: OpenRouter puts the
    reset into the body, as an epoch in milliseconds."""
    return api_error(429, {"error": {
        "message": "Rate limit exceeded: free-models-per-day-high-balance. ",
        "code": 429,
        "metadata": {"headers": {
            "X-RateLimit-Limit": "1000", "X-RateLimit-Remaining": "0",
            "X-RateLimit-Reset": str(int((time.time() + reset_in) * 1000)),
        }},
    }})


def test_what_counts_as_the_provider_being_down():
    """Down is about the provider or the account; anything else is about the
    one request. OpenRouter sends 403 for a key over its spending limit too,
    and only moderation is per request."""
    for status in (401, 402, 429):
        assert llm._certain(api_error(status)) and llm._outage(api_error(status)), status
    key_limit = api_error(403, {"error": {"code": 403, "message": "Key limit exceeded"}})
    assert llm._certain(key_limit), "a key over its limit is the account, not the post"
    assert not llm._outage(moderated()), "moderation is about this one input"
    for status in (404, 408, 500, 502, 503):
        error = api_error(status)
        assert llm._outage(error) and not llm._certain(error), \
            f"{status}: usually the provider, sometimes the request"
    for status in (400, 413, 422):
        assert not llm._outage(api_error(status)), status
    request = httpx2.Request("POST", "https://llm.test")
    assert llm._outage(openai.APIConnectionError(request=request))
    assert llm._outage(openai.APITimeoutError(request=request))
    assert not llm._outage(RuntimeError("401 subscription expired")), \
        "only what the provider said, never a guess from the words"


def test_the_reset_is_read_wherever_the_provider_puts_it():
    now = time.time()
    assert 3590 < llm._reset_after(daily_limit(3600)) <= 3600, "OpenRouter: the body, in ms"
    assert llm._reset_after(api_error(429, None, {"Retry-After": "7"})) == 7.0
    date = email.utils.formatdate(now + 120, usegmt=True)
    assert 110 < llm._reset_after(api_error(429, None, {"Retry-After": date})) <= 120, \
        "Retry-After as a date"
    assert 50 < llm._reset_after(api_error(429, None, {"X-RateLimit-Reset": str(int(now + 60))})) <= 60, \
        "an epoch in seconds"
    assert llm._reset_after(api_error(429, None, {"x-ratelimit-reset": "30"})) == 30.0, \
        "or the delay itself"
    for nothing in (api_error(429), api_error(429, "<html>busy</html>"),
                    api_error(503, {"error": {"metadata": "x"}}), RuntimeError("no response")):
        assert llm._reset_after(nothing) is None, nothing


def test_last_nights_rate_limit_is_waited_out_not_answered_no():
    """A night of 429s used to go into "мимо", post by post, while the alert
    said the pipeline had stopped. The call now waits for the reset the
    provider named and then answers — however many tries that takes."""
    calls = []
    failures = llm._JSON_ATTEMPTS + llm._STALL_AFTER  # more than any other failure gets

    async def create(**kw):
        calls.append(time.monotonic())
        if len(calls) <= failures:
            raise daily_limit(0.1)
        return answered('{"ids": [0]}')

    saved = cfg.llm_alert_after
    cfg.llm_alert_after = 2
    try:
        with provider(create, retry_min=0.01, retry_max=5.0) as alerts:
            assert asyncio.run(llm.classify(["ищу разработчика", "мем"])) == [True, False], \
                "the batch is classified, not waved through to stage 2"
            assert len(calls) == failures + 1
            assert all(b - a >= 0.08 for a, b in zip(calls, calls[1:])), \
                "each try waits for the reset, not for the backoff"
            assert llm.state() == [], "nothing paused, nothing failing"
            warned = alerts[0]
            assert "не теряются" in warned and "в очереди" in warned, \
                "the admins hear that the posts are kept, not that parsing stopped"
            assert "сбросится в" in warned, "and when the provider says it is back"
            assert cfg.model_cheap in warned, "and which model it is"
            assert "free-models-per-day" in warned, "with the provider's own words"
            assert "снова отвечает" in alerts[-1]
    finally:
        cfg.llm_alert_after = saved


def test_a_long_reset_is_still_asked_about_every_few_minutes():
    """A daily limit resets at midnight UTC, but credits bought at nine in the
    morning lift it at nine: the provider is asked again after LLM_RETRY_MAX."""
    with provider(None, retry_min=15, retry_max=600):
        gate = llm._gate("m")
        assert llm._hold(gate, daily_limit(10 * 3600), probe=False) == 600
        assert gate.resume_at is not None and gate.resume_at - time.time() > 9 * 3600, \
            "the reset itself is kept for the alert"
        assert 39 < llm._hold(gate, daily_limit(40), probe=True) <= 40, "a nearer one is waited out"
        assert llm._hold(gate, daily_limit(0.5), probe=True) == 15, "never sooner than LLM_RETRY_MIN"
        assert llm._hold(gate, daily_limit(-5), probe=True) == 15, "nor a reset already gone"
        gate.up()
        assert llm._hold(gate, api_error(503), probe=False) == 15
        assert llm._hold(gate, api_error(503), probe=True) == 30, "no reset named: the backoff doubles"
        assert llm._hold(gate, api_error(503), probe=False) <= 30, \
            "a call already in flight joins the wait instead of doubling it again"
        for _ in range(10):
            wait = llm._hold(gate, api_error(503), probe=True)
        assert wait == 600, "up to LLM_RETRY_MAX"
        assert paused() == ["m"] and llm._gate("other").down_until is None, \
            "limits are per model, and so is the pause"


def test_a_provider_that_is_down_is_asked_by_one_call_at_a_time():
    """Five calls fail together; after that one of them at a time goes to see
    whether the provider is back, and all five get their answer once it is."""
    state = {"down": True, "calls": 0, "probing": 0, "most": 0}

    async def create(**kw):
        state["calls"] += 1
        probing = state["calls"] > 5 and state["down"]
        if probing:
            state["probing"] += 1
            state["most"] = max(state["most"], state["probing"])
        try:
            if state["calls"] <= 5:
                await first_wave.wait()
            else:
                await asyncio.sleep(0.005)
            if state["down"]:
                raise daily_limit(-1)  # a limit with no useful reset: the backoff decides
            return answered('{"ok": %d}' % state["calls"])
        finally:
            if probing:
                state["probing"] -= 1

    async def go():
        calls = [asyncio.create_task(llm._json_call("m", "s", str(i))) for i in range(5)]
        while state["calls"] < 5:
            await asyncio.sleep(0)
        first_wave.set()
        for _ in range(20):
            await asyncio.sleep(0)
        # The first probe is 0.2s away, so nothing but the first wave has run.
        assert llm._gate("m").backoff == cfg.llm_retry_min, \
            "five calls failing at once are one failure, not five doublings"
        await asyncio.sleep(0.5)
        assert state["calls"] > 5 and state["most"] == 1, \
            "never more than one call at a time while it is down"
        state["down"] = False
        return await asyncio.wait_for(asyncio.gather(*calls), 5)

    with provider(create, retry_min=0.2, retry_max=0.2):
        first_wave = asyncio.Event()
        results = asyncio.run(go())
    assert len(results) == 5 and all("ok" in r for r in results)


def test_one_models_trouble_is_its_own():
    """A free model on its daily limit used to trip the one counter every
    model shared: a 🚨 and a ✅ per order, all day."""
    async def create(**kw):
        if kw["model"] == "other-model":
            raise api_error(400, {"error": {"message": "nope"}})
        return answered('{"ids": []}')

    saved = cfg.llm_alert_after
    cfg.llm_alert_after = 1
    try:
        with provider(create) as alerts:
            async def day():
                for _ in range(4):
                    with contextlib.suppress(openai.BadRequestError):
                        await llm._json_call("other-model", "s", "u")
                    await llm._json_call(cfg.model_cheap, "s", "u")
            asyncio.run(day())
            assert len(alerts) == 1, alerts
            assert "other-model" in alerts[0] and "сообщения не теряются" in alerts[0], \
                "and says what it costs: the posts wait in the queue, nothing is lost"
            assert llm.state() == [("other-model", 4, False)]
    finally:
        cfg.llm_alert_after = saved


def test_a_card_and_stage_1_still_give_up_on_a_refusal():
    """400 is about this request. The call retries it like an answer with no
    JSON and then raises; stage 1 waves the batch through to stage 2."""
    calls = []

    async def create(**kw):
        calls.append(kw)
        raise api_error(400, {"error": {"message": "Provider returned error"}})

    with provider(create):
        try:
            asyncio.run(llm._json_call("m", "s", "u"))
        except openai.BadRequestError:
            pass
        else:
            raise AssertionError("a refusal still ends in a raise")
        assert len(calls) == llm._JSON_ATTEMPTS
        assert paused() == [], "one request refused is not the provider down"
        assert llm._gate("m").fails == 1, "one call, one failure"
        assert asyncio.run(llm.classify(["a", "b"])) == [True, True]


def test_an_empty_answer_is_no_answer():
    """A reasoning model out of tokens, a content filter, a 200 with no choices:
    each used to read as "{}" — no ids, so a whole batch of "no" from stage 1,
    and "not an order" from stage 2."""
    for nothing in (answered(""), answered("  \n"), answered(None),
                    type("R", (), {"choices": None})(), type("R", (), {"choices": []})()):
        try:
            llm._content(nothing)
        except json.JSONDecodeError:
            pass
        else:
            raise AssertionError(f"{nothing!r} is not an answer")
    replies = iter([answered(""), type("R", (), {"choices": None})(), answered('{"ids": [1]}')])

    async def create(**kw):
        return next(replies)

    with provider(create):
        assert asyncio.run(llm.classify(["мем", "ищу разработчика"])) == [False, True], \
            "retried until something is said"

    async def shapeless(**kw):
        return answered('{"answer": "yes"}')

    with provider(shapeless):
        assert asyncio.run(llm.classify(["a", "b"])) == [True, True], \
            "an object without ids is not stage 1 saying no to everything"


def test_both_gates_count_workflow_automation_as_development():
    """The mailed boards are n8n and Make work. A gate that does not name it
    reads the whole board as not_niche, which is dropped without a card."""
    for prompt in (llm.CLASSIFY_PROMPT, llm.PARSE_PROMPT):
        assert "n8n" in prompt and "Make" in prompt and "automation" in prompt


def test_both_gates_read_every_niche_orders_and_vacancies():
    """The feed is for freelancers and job seekers in its niches, not one
    team's: both gates name every niche and let
    vacancies through, stage 2 answers in the section and reasons the code
    knows, and nothing speaks of a team taking the work any more."""
    for prompt in (llm.CLASSIFY_PROMPT, llm.PARSE_PROMPT):
        low = prompt.lower()
        assert all(word in low for word in (
            "development", "design", "video", "3d graphics", "web3", "vacanc")), prompt
        assert "the team" not in low and "we offer" not in low and "we take" not in low
        assert "copywriting" in low and "smm" in low, "named as outside the niches"
    for reason in llm.REJECT_REASONS:
        assert f'"{reason}"' in llm.PARSE_PROMPT, reason
    assert '"order" | "vacancy"' in llm.PARSE_PROMPT
    assert '"vacancy"' not in llm.PARSE_PROMPT.split('"reject":', 1)[1].split("\n", 1)[0], \
        "a vacancy is a section, not a reason"


def test_stage_2_does_not_take_the_word_freelance_for_an_order():
    """The definition once called any contract, freelance or monthly-paid work
    an order, and an order when unsure: "Freelance Data Engineer (Fresher),
    ₹15,000-20,000 per month" came as one. What decides is an end to the work,
    and the seat with an employer is asked about before it."""
    rule = llm.PARSE_PROMPT.split("QUALIFIES:", 1)[1].split("THE NICHES", 1)[0]
    assert "Never decide it by the words" in rule
    assert all(f'"{word}"' in rule for word in ("freelance", "contract", "remote"))
    assert "it is an order" not in rule.lower(), "nothing is an order by default of doubt"
    assert rule.index('1. "vacancy"') < rule.index('2. "order"') < rule.index('3. "vacancy"')


def test_stage_2_says_on_is_order_s_own_line_that_a_vacancy_is_one():
    """Beside `"section": "order" | "vacancy"`, a model reads `is_order` as
    "an order, not a vacancy" and answers false for a staff vacancy, which
    drops it: nemotron-3.5-super did so for a third of the vacancies in
    evals/hard_cases.jsonl and for one in a week of Hacker News, though the
    paragraph after the keys says a vacancy is is_order true. The key's own
    line is what the model reads as it writes the answer."""
    line = next(s for s in llm.PARSE_PROMPT.splitlines() if s.lstrip().startswith('"is_order":'))
    assert "vacancy" in line, line

