"""A chain of models: the free ones first, the paid reserve behind them.

Run through test_pipeline.py at the repo root.
"""

import asyncio
import contextlib
import json
import os
import time
from collections import Counter

import httpx2
import openai

from src.tgparser.core import config, llm, pipeline, store
from src.tgparser.core.config import cfg
from src.tgparser.delivery import telegram as bot
from tests.helpers import (
    Msg,
    _restart,
    _settle,
    answered,
    api_error,
    args,
    balanced,
    drain,
    journalled,
    paused,
    plain_all,
    post,
    provider,
    queued,
    quick_pipeline,
    stage_1_answers_all,
)

FREE, SECOND, PAID = "nim:free-model", "openrouter:free-model-2:free", "openrouter:paid-model"
CHAIN = f"{FREE} {PAID}"


@contextlib.contextmanager
def chain_of(create, retry_min: float = 0.01, retry_max: float = 0.05):
    """provider(), with the provider told apart: `create(link, **kw)` gets the
    model it answers as, spelled the way MODEL_* spells it."""
    def client(name=config.DEFAULT_PROVIDER):
        class Fake:
            class chat:
                class completions:
                    @staticmethod
                    async def create(**kw):
                        return await answer(str(config.Link(name, kw["model"])), **kw)
        return Fake

    answer = create
    with provider(None, retry_min, retry_max) as alerts:
        llm.client = client
        yield alerts


def test_a_rate_limited_free_model_hands_the_call_on_and_takes_it_back():
    """NIM's 429 costs the call nothing: the same call is answered by the paid
    model at once, the free one is not asked while it is paused, and once it is
    due one call goes to see — after which it carries the traffic again."""
    calls = []
    state = {"limited": True}

    async def create(link, **kw):
        calls.append(link)
        if link == FREE and state["limited"]:
            raise api_error(429, {"error": {"message": "Too Many Requests"}})
        return answered('{"ids": [0]}')

    before = llm.answered(CHAIN)
    with chain_of(create, retry_min=1.0, retry_max=2.0) as alerts:
        async def go():
            assert await llm._json_call(CHAIN, "s", "u") == {"ids": [0]}
            assert calls == [FREE, PAID], "the same call, answered by the next model at once"
            assert paused() == [FREE]
            await llm._json_call(CHAIN, "s", "u")
            assert calls[2:] == [PAID], "a paused model is not asked at all"
            await asyncio.sleep(1.05)
            state["limited"] = False
            await llm._json_call(CHAIN, "s", "u")
            assert calls[3:] == [FREE], "once it is due, one call goes to see, and it is back"
            await llm._json_call(CHAIN, "s", "u")
            assert calls[4:] == [FREE]

        asyncio.run(go())
        assert paused() == [] and not alerts, "a free model resting is not news"
    assert llm.answered(CHAIN) - before == 4, "every answer counts for the chain, whoever gave it"


def test_a_free_model_that_is_down_is_gone_around_at_the_first_failure():
    """A lone model gets three tries before its post is set aside; with a model
    behind it there is no reason to try it twice."""
    request = httpx2.Request("POST", "https://llm.test")
    for failure in (api_error(503), api_error(404), openai.APITimeoutError(request=request),
                    openai.APIConnectionError(request=request)):
        calls = []

        async def create(link, **kw):
            calls.append(link)
            if link == FREE:
                raise failure
            return answered('{"ids": []}')

        with chain_of(create):
            assert asyncio.run(llm._json_call(CHAIN, "s", "u")) == {"ids": []}, failure
            assert calls == [FREE, PAID], (failure, calls)
            assert paused() == [FREE], failure


def test_a_call_that_never_ends_is_a_timeout_however_alive_its_connection():
    """24.12: OpenRouter kept a call to a free model open with blanks for ten
    minutes and more. The SDK's timeout counts from the last byte, so it never
    came, and the posts behind that call waited with it."""
    calls = []

    async def create(link, **kw):
        calls.append(link)
        if link == FREE:
            await asyncio.sleep(30)
        return answered('{"ids": []}')

    nim = cfg.providers["nim"]
    cfg.providers["nim"] = nim._replace(timeout=0.05)
    try:
        with chain_of(create):
            assert asyncio.run(asyncio.wait_for(llm._json_call(CHAIN, "s", "u"), 5)) == {"ids": []}
            assert calls == [FREE, PAID], "the next model answers the same call"
            assert paused() == [FREE], "and the silent one rests like any that is down"
    finally:
        cfg.providers["nim"] = nim
    assert llm._brief(TimeoutError()) == "таймаут"


def test_a_refusal_moves_the_request_on_and_pauses_nobody():
    """A 400 is about the request — a context too long for the free model, say.
    The paid one gets that request; the free one keeps everybody else's."""
    calls = []

    async def create(link, **kw):
        calls.append(link)
        if link == FREE and "TOO LONG" in kw["messages"][1]["content"]:
            raise api_error(400, {"error": {"message": "context length exceeded"}})
        return answered('{"ids": []}')

    with chain_of(create):
        async def go():
            await llm._json_call(CHAIN, "s", "TOO LONG")
            assert calls == [FREE, PAID]
            assert paused() == [], "one request refused is not the model down"
            await llm._json_call(CHAIN, "s", "short")
            assert calls[2:] == [FREE], "the next request is the free model's again"
            assert llm._on_reserve == {}, "the reserve took one request, not the traffic"

        asyncio.run(go())

    # Refused by every model: raised, as a lone model's refusal always was.
    async def refuse(link, **kw):
        raise api_error(400, {"error": {"message": "nope"}})

    with chain_of(refuse):
        try:
            asyncio.run(llm._json_call(CHAIN, "s", "u"))
        except openai.BadRequestError:
            pass
        else:
            raise AssertionError("a request nobody will take ends in a raise")


def test_no_json_from_a_free_model_sends_the_retry_to_the_next():
    """At temperature 0 a model that could not answer in JSON once will not the
    second time either. A router alias would; a free model does not."""
    calls = []

    async def create(link, **kw):
        calls.append(link)
        return answered("I think the answer is yes" if link == FREE else '{"ids": [1]}')

    with chain_of(create):
        data = asyncio.run(llm._json_call(CHAIN, "s", "u", check=lambda d: None if llm._ids(d) is not None else "no ids"))
        assert data == {"ids": [1]} and calls == [FREE, PAID]
        assert paused() == [], "a model that answered is not down"

    # With the reserve down, it is asked again rather than the call waiting.
    calls.clear()
    replies = iter(["nope", '{"ids": [2]}'])

    async def reserve_down(link, **kw):
        calls.append(link)
        if link == PAID:
            raise api_error(429, {"error": {"message": "Rate limit exceeded"}})
        return answered(next(replies))

    with chain_of(reserve_down, retry_min=5, retry_max=5):
        assert asyncio.run(llm._json_call(CHAIN, "s", "u")) == {"ids": [2]}
        assert calls == [FREE, PAID, FREE], calls


def test_an_answer_with_no_niche_sends_the_post_to_the_next_model():
    """A free model that lets a post through without naming a niche of the
    catalog has not answered: the reserve is asked, and its niche is the one
    stored. A model that turns the post away needs to name none."""
    calls = []
    order = {"is_order": True, "section": "order", "reject": None,
             "evidence": "логотип для кофейни", "title": "Логотип для кофейни"}

    async def create(link, **kw):
        calls.append(link)
        return answered(json.dumps(order if link == FREE
                                   else {**order, "niches": {"design": ["brand"]}}))

    saved = cfg.model_smart
    cfg.model_smart = CHAIN
    try:
        with chain_of(create):
            data = asyncio.run(llm.parse([], "Нужен логотип для кофейни, 5 000 ₽"))
            assert calls == [FREE, PAID], calls
            assert data["niches"] == {"design": ["brand"]}, data

        calls.clear()

        async def not_ours(link, **kw):
            calls.append(link)
            return answered(json.dumps({**order, "reject": "not_niche", "evidence": None}))

        with chain_of(not_ours):
            data = asyncio.run(llm.parse([], "Нужен копирайтер на 10 статей"))
            assert calls == [FREE] and data["reject"] == "not_niche", (calls, data)

        # A vacancy named as a reason, the way the prompt used to ask, lets
        # the post through like any vacancy: with no niche, it is no answer
        # either (R15-007).
        calls.clear()
        hire = {**order, "is_order": False, "reject": "vacancy", "title": "Дизайнер в штат"}

        async def the_old_way(link, **kw):
            calls.append(link)
            return answered(json.dumps(hire if link == FREE
                                       else {**hire, "niches": {"design": ["brand"]}}))

        with chain_of(the_old_way):
            data = asyncio.run(llm.parse([], "Ищем дизайнера логотипов в штат, Acme"))
            assert calls == [FREE, PAID], calls
            assert data["section"] == "vacancy" and data["niches"] == {"design": ["brand"]}, data
    finally:
        cfg.model_smart = saved


def test_a_post_no_model_names_a_niche_for_is_turned_away_not_asked_all_week():
    """When every try of the chain answers and none names a niche of the
    catalog, that is the chain's verdict: the post is turned away as
    `no_niche`, counted and journalled with what the model wrote. It used to
    be set aside and asked again every six hours for the week the queue
    keeps it, three calls a time, and end as nothing."""
    calls = []
    nameless = {"is_order": True, "section": "order", "reject": None,
                "evidence": "тексты для сайта", "title": "Тексты для сайта",
                "niches": {"copywriting": []}}

    async def create(link, **kw):
        calls.append(link)
        return answered(json.dumps(nameless, ensure_ascii=False))

    saved = cfg.model_smart
    cfg.model_smart = CHAIN
    try:
        with chain_of(create):
            data = asyncio.run(llm.parse([], "Нужны тексты для сайта студии, 10 000 ₽"))
        assert calls == [FREE, PAID, PAID], calls
        assert pipeline.stage_2_outcome(data) == ("rejected", llm.NO_NICHE), data
        assert data["niches"] == {} and data["tier"] == "b", data

        # A try that was no answer at all, and it is no verdict: set aside and
        # asked again, as before.
        calls.clear()

        async def then_refused(link, **kw):
            calls.append(link)
            if len(calls) == 1:
                return answered(json.dumps(nameless))
            raise api_error(400, "bad request")

        with chain_of(then_refused):
            try:
                asyncio.run(llm.parse([], "Нужны тексты для сайта студии, 10 000 ₽"))
            except (json.JSONDecodeError, openai.APIError):
                pass
            else:
                raise AssertionError("a refusal among the tries is no verdict")

        # Through the pipeline: one try, a verdict, off the queue.
        calls.clear()
        source = "chain:nameless"
        with chain_of(create):
            asyncio.run(pipeline._handle(post(source, "1", "Нужны тексты для сайта, 10 000 ₽",
                                              "https://t.me/c/78/1")))
        assert len(calls) == 3, calls
        row = journalled(source, "1")
        assert (row["outcome"], row["reason"]) == ("rejected", llm.NO_NICHE), row
        assert row["stage2"]["raw"]["niches"] == {"copywriting": []}, row["stage2"]
        today = store.day()
        assert store.stats_between(today, today)[source].get(f"rej:{llm.NO_NICHE}") == 1
    finally:
        cfg.model_smart = saved


def test_nobody_waits_for_a_free_model_being_probed():
    """A lone model's probe makes every other call wait for it: there is
    nowhere else to go. In a chain there is."""
    state = {"down": True}

    async def create(link, **kw):
        if link == PAID:
            return answered('{"ok": "paid"}')
        if state["down"]:
            raise api_error(429, {"error": {"message": "Rate limit exceeded"}})
        await release.wait()  # the probe hangs
        return answered('{"ok": "free"}')

    async def go():
        assert await llm._json_call(CHAIN, "s", "u") == {"ok": "paid"}
        state["down"] = False
        await asyncio.sleep(0.03)  # due for its probe
        probing = asyncio.create_task(llm._json_call(CHAIN, "s", "probe"))
        await asyncio.sleep(0.01)
        others = await asyncio.wait_for(
            asyncio.gather(*(llm._json_call(CHAIN, "s", str(i)) for i in range(3))), 1
        )
        assert others == [{"ok": "paid"}] * 3, "they go to the paid model, not behind the probe"
        release.set()
        assert await probing == {"ok": "free"}

    with chain_of(create):
        release = asyncio.Event()
        asyncio.run(go())


def test_with_every_model_down_the_chain_waits_as_one_model_did():
    """Nothing to fall back to: the call waits, the posts with it, and the
    admins hear that none of the models answers — and when one does."""
    state = {"down": True}
    calls = Counter()

    async def create(link, **kw):
        calls[link] += 1
        if state["down"]:
            raise api_error(429, {"error": {"message": "Rate limit exceeded"}})
        return answered('{"ids": []}')

    saved = cfg.llm_alert_after
    cfg.llm_alert_after = 2
    try:
        with chain_of(create, retry_min=0.01, retry_max=0.02) as alerts:
            async def go():
                call = asyncio.create_task(llm._json_call(CHAIN, "s", "u"))
                await _settle(lambda: calls[PAID] >= 4)
                assert not call.done(), "nothing answered: the call waits, it does not fail"
                state["down"] = False
                assert await asyncio.wait_for(call, 2) == {"ids": []}

            asyncio.run(go())
    finally:
        cfg.llm_alert_after = saved
    warned = [text for text in alerts if "не отвечает" in text]
    assert warned and "ни одна модель" in warned[0] and FREE in warned[0] and PAID in warned[0], alerts
    assert "снова отвечает" in alerts[-1], "whichever model answers first closes it"


def test_a_chain_stalls_only_when_all_of_it_fails():
    """Stalled is about the stage, so a free model's 5xx never counts toward it:
    only the failures with nothing left to go to do."""
    for slow in (FREE, PAID):
        calls = Counter()

        async def create(link, **kw):
            calls[link] += 1
            if link == slow:
                # One of them slower than the other's pause, as on a busy host:
                # which failures go around must not decide what the check sees.
                await asyncio.sleep(0.01)
            raise api_error(503, {"error": {"message": "upstream error"}})

        with chain_of(create, retry_min=0.001, retry_max=0.002):
            try:
                asyncio.run(llm._json_call(CHAIN, "s", "u"))
            except llm.Stalled:
                pass
            else:
                raise AssertionError("a chain that is out entirely hands its post back")
        # The first failure always has the untried reserve to go to, and does
        # not count: a chain that counted it would stall after _STALL_AFTER calls.
        assert sum(calls.values()) > llm._STALL_AFTER, (slow, calls)
        assert calls[FREE] >= 1 and calls[PAID] >= 1, (slow, calls)


def test_a_retired_model_is_reported_at_once_and_rested_long():
    """NIM retires models and answers 410 for them, before it looks at the key.
    It is not coming back: said at once, asked again only every LLM_RETRY_MAX."""
    retired = api_error(410, {
        "type": "about:blank", "title": "Gone", "status": 410,
        "detail": "The model 'meta/llama-3.3-70b-instruct' has reached its end of life"
                  " on 2026-08-26T09:00:00Z and is no longer available.",
    })
    assert llm._certain(retired) and llm._outage(retired), "never this request's doing"
    calls = []

    async def create(link, **kw):
        calls.append(link)
        if link == FREE:
            raise retired
        return answered('{"ids": []}')

    with chain_of(create, retry_min=0.01, retry_max=5) as alerts:
        async def go():
            for _ in range(3):
                await llm._json_call(CHAIN, "s", "u")
                await asyncio.sleep(0.02)

        asyncio.run(go())
        assert calls == [FREE, PAID, PAID, PAID], "rested for LLM_RETRY_MAX, not LLM_RETRY_MIN"
        assert len(alerts) == 1, alerts
        assert "снята" in alerts[0] and FREE in alerts[0] and "MODEL_" in alerts[0]
        assert llm.chain_state(CHAIN)[0]["gone"] == 410


def test_a_second_free_model_takes_over_before_the_paid_one():
    calls = []
    limited = {FREE}
    three = f"{FREE} {SECOND} {PAID}"

    async def create(link, **kw):
        calls.append(link)
        if link in limited:
            raise api_error(429, {"error": {"message": "Rate limit exceeded"}})
        return answered('{"ids": []}')

    with chain_of(create, retry_min=5, retry_max=5):
        async def go():
            await llm._json_call(three, "s", "u")
            assert calls == [FREE, SECOND], "the second free model, and the reserve untouched"
            limited.add(SECOND)
            await llm._json_call(three, "s", "u")
            assert calls[2:] == [SECOND, PAID], "the paid one only once both free ones are out"
            await llm._json_call(three, "s", "u")
            assert calls[4:] == [PAID]

        asyncio.run(go())


def test_the_admins_hear_when_only_the_paid_model_is_left():
    """Money, not posts: once, after LLM_FALLBACK_ALERT_AFTER, and once when a
    free model answers again."""
    state = {"limited": True}

    async def create(link, **kw):
        if link == FREE and state["limited"]:
            raise api_error(429, {"error": {"message": "Rate limit exceeded"}})
        return answered('{"ids": []}')

    saved = cfg.llm_fallback_alert_after
    cfg.llm_fallback_alert_after = 0.05
    try:
        with chain_of(create, retry_min=0.01, retry_max=0.02) as alerts:
            async def go():
                await llm._json_call(CHAIN, "s", "u")
                assert not alerts, "a stretch on the reserve is news only once it lasts"
                await asyncio.sleep(0.06)
                for _ in range(3):
                    await llm._json_call(CHAIN, "s", "u")
                assert len(alerts) == 1 and "платно" in alerts[0] and PAID in alerts[0], alerts
                assert "429" in alerts[0], "and why the free one is out"
                state["limited"] = False
                await asyncio.sleep(0.05)
                await llm._json_call(CHAIN, "s", "u")
                assert len(alerts) == 2 and "снова отвечают" in alerts[1], alerts

            asyncio.run(go())
    finally:
        cfg.llm_fallback_alert_after = saved


def test_a_model_that_refuses_json_mode_is_asked_without_it():
    """Some NIM models answer response_format with a 400 instead of ignoring
    it. The model is asked again without, and from then on never with."""
    seen = []

    async def create(link, **kw):
        seen.append("response_format" in kw)
        if "response_format" in kw:
            raise api_error(400, {"error": {
                "message": "response_format json_object is not supported for this model"}})
        return answered('Sure: {"ids": [0]}')

    with chain_of(create):
        async def go():
            assert await llm._json_call(FREE, "s", "u") == {"ids": [0]}
            assert seen == [True, False]
            await llm._json_call(FREE, "s", "u")
            assert seen[2:] == [False], "remembered"

        asyncio.run(go())
        assert paused() == [] and not llm.chain_state(FREE)[0]["json_mode"]


def test_thinking_out_loud_is_not_the_answer():
    thought = '<think>maybe {"ids": [5]}? no</think>\n{"ids": [1]}'
    assert llm._loads(llm._content(answered(thought))) == {"ids": [1]}
    # Gemma on Google's API, as it answered the probe: the format it was asked
    # for, quoted in the thought, would otherwise be dug out as the answer.
    gemma = ('<thought>*   Output Format: `{"ids": [<list of IDs>]}`.\n'
             '    *   `{"ids": [0]}`</thought>{"ids": [0]}')
    assert llm._loads(llm._content(answered(gemma))) == {"ids": [0]}
    for unfinished in ('<think>still going {"ids": [5]}', "<think>x</think>  ",
                       '<thought>still going {"ids": [5]}'):
        try:
            llm._content(answered(unfinished))
        except json.JSONDecodeError:
            pass
        else:
            raise AssertionError(f"{unfinished!r} said nothing")


def test_model_chains_are_read_the_way_the_env_writes_them():
    links, Link = config.links, config.Link
    assert links("gpt-4o-mini") == (Link("llm", "gpt-4o-mini"),), "a bare name, as it always was"
    assert links("nim:a/b openrouter:q/w:free, openrouter:p") == (
        Link("nim", "a/b"), Link("openrouter", "q/w:free"), Link("openrouter", "p"))
    assert links("meta-llama/x:free") == (Link("llm", "meta-llama/x:free"),), \
        "a colon of the model's own is not a provider"
    assert [str(one) for one in links("llm:gpt-4o NIM:a")] == ["gpt-4o", "nim:a"]
    saved = cfg.model_cheap, dict(cfg.providers)
    try:
        for spec, said in (("nim:a", "NIM_API_KEY"), ("nim:", "no model"),
                           ("gpt-4o gpt-4o", "twice"), ("  ", "empty")):
            cfg.model_cheap = spec
            try:
                config.validate()
            except SystemExit as exc:
                assert said in str(exc) and "MODEL_CHEAP" in str(exc), (spec, exc)
            else:
                raise AssertionError(f"MODEL_CHEAP={spec!r} must stop the start")
        cfg.providers["nim"] = cfg.providers["nim"]._replace(api_key="k")
        cfg.model_cheap = "nim:a gpt-4o-mini"
        config.validate()
    finally:
        cfg.model_cheap = saved[0]
        cfg.providers.clear()
        cfg.providers.update(saved[1])


def test_the_stats_say_which_model_answered_and_what_the_reserve_took():
    free, paid = "nim:stats-free", "openrouter:stats-paid"
    state = {"limited": False}

    async def create(link, **kw):
        if link == free and state["limited"]:
            raise api_error(429, {"error": {"message": "Rate limit exceeded"}})
        resp = answered('{"ids": []}')
        resp.usage = type("U", (), {"total_tokens": 1500})()
        return resp

    today = store.day()
    before = store.llm_stats(today, today)
    with chain_of(create, retry_min=5, retry_max=5):
        async def go():
            for limited in (False, False, True, True):
                state["limited"] = limited
                await llm._json_call(f"{free} {paid}", "s", "u")

        asyncio.run(go())
    after = store.llm_stats(today, today)
    delta = {kind: n - before.get(kind, 0) for kind, n in after.items()}
    assert delta[f"llm:{free}"] == 2 and delta[f"llm:{paid}"] == 2, delta
    assert delta[f"llm-tok:{free}"] == 3000 and delta["llm-reserve"] == 2, delta
    assert store.GLOBAL not in store.stats_between(today, today), "not a feed's traffic"

    rows, total = bot.llm_usage({"llm:nim:a": 90, "llm:openrouter:b": 10,
                                 "llm-tok:nim:a": 1_200_000, "llm-reserve": 10})
    assert rows == [("a · nim", 90, "1.2M"), ("b · openrouter", 10, "-")], rows
    assert total == "всего 100 · резерв 10 (10%)", total
    assert bot.llm_usage({"llm:nim:a": 645, "llm-reserve": 1})[1] == "всего 645 · резерв 1 (<1%)", \
        "one paid answer in hundreds is not 0%"
    assert bot.llm_usage({}) == ([], "")
    report = plain_all(bot.render_stats("Итоги", {"telegram:-1": {"seen": 1}}, {}, [], {},
                                        models={"llm:nim:a": 3}))
    assert "Модели: всего 3" in report and "a · nim · 3" in report, report


def test_status_and_llm_show_every_model_of_a_chain():
    saved = cfg.model_cheap, cfg.model_smart, dict(cfg.providers)
    cfg.model_cheap = cfg.model_smart = CHAIN
    cfg.providers["nim"] = cfg.providers["nim"]._replace(api_key="secret-nim-key")
    cfg.providers["openrouter"] = cfg.providers["openrouter"]._replace(api_key="")
    try:
        with chain_of(None, retry_min=60, retry_max=60):
            gate = llm._gate(FREE)
            gate.down_until, gate.error, gate.fails = time.monotonic() + 60, "429", 2
            status = "\n".join(bot.status_lines())
            assert "🔴 stage 1, stage 2: отвечают 1 из 2 - только резерв, платно" in status, status
            assert f"⏸ {bot._short(FREE)} - пауза до" in status, "what is down, once"
            assert "NIM_API_KEY задан" in status and "OPENROUTER_API_KEY НЕ ЗАДАН" in status
            assert "<mark>🔑 НЕ ЗАДАН: OPENROUTER_API_KEY</mark>" in status, "and above it all"
            assert "secret-nim-key" not in status and balanced(status)
            text = "\n".join(bot.llm_lines(7))
            assert f"🟢 {bot._short(PAID)} · <i>резерв</i>" in text and "пауза до" in text, text
            assert f"<code>{FREE}</code>" in text, "the whole link where it gets copied"
            assert text.count("ошибок подряд: 2") == 1, "a model in two chains, its failure once"
            assert "ошибок подряд: 2" in text and "последняя: 429" in text and balanced(text)
            assert "https://integrate.api.nvidia.com/v1" in text and "за 7 дн." in text
            assert "secret-nim-key" not in text
            admin, stranger = Msg(user_id=7), Msg(user_id=999)
            asyncio.run(bot.cmd_llm(admin, args("")))
            asyncio.run(bot.cmd_llm(stranger, args("")))
            assert "Модели" in admin.replies[0] and "только для админов" in stranger.replies[0]
    finally:
        cfg.model_cheap, cfg.model_smart = saved[:2]
        cfg.providers.clear()
        cfg.providers.update(saved[2])


def test_posts_flow_through_the_reserve_while_the_free_models_are_limited():
    """The pipeline end to end on chains: NIM limited the whole time, every
    post read by the paid models, and nothing the admins need to hear about
    until it has lasted."""
    feed = "chain:feed"

    async def create(link, **kw):
        if link.startswith("nim:"):
            raise api_error(429, {"error": {"message": "Rate limit exceeded"}})
        if link == "openrouter:cheap-paid":
            return stage_1_answers_all(kw)
        return answered('{"is_order": false}')

    async def go():
        drain()
        for i in range(4):
            assert await pipeline.sink(post(feed, str(i), f"нужен бот {i}", f"https://t.me/c/12/{i}"))
        worker = asyncio.create_task(pipeline.run())
        await _settle(lambda: not queued(feed))
        await _restart(worker)

    saved = cfg.model_cheap, cfg.model_smart
    cfg.model_cheap = "nim:cheap openrouter:cheap-paid"
    cfg.model_smart = "nim:smart openrouter:smart-paid"
    try:
        with chain_of(create, retry_min=0.01, retry_max=0.02) as alerts, quick_pipeline():
            asyncio.run(go())
    finally:
        cfg.model_cheap, cfg.model_smart = saved
    today = store.day()
    counts = store.stats_between(today, today)[feed]
    assert counts["dropped"] == 4 and "unparsed" not in counts, counts
    assert not any("не отвечает" in text for text in alerts), alerts


def test_calls_waiting_for_one_model_notice_another_come_back():
    """Everything down, five calls waiting. The reserve comes back first —
    credits bought — while the free model stays limited: all five go to it at
    once, instead of each sitting out another backoff of the free one."""
    state = {"paid": False}

    async def create(link, **kw):
        if link == PAID and state["paid"]:
            return answered('{"ids": []}')
        raise api_error(429, {"error": {"message": "Rate limit exceeded"}})

    async def go():
        calls = [asyncio.create_task(llm._json_call(CHAIN, "s", str(i))) for i in range(5)]
        await asyncio.sleep(0.3)
        assert not any(call.done() for call in calls)
        state["paid"] = True
        started = time.monotonic()
        await asyncio.wait_for(asyncio.gather(*calls), 5)
        return time.monotonic() - started

    with chain_of(create, retry_min=0.2, retry_max=1.0):
        took = asyncio.run(go())
    assert took < 1.5, f"{took:.2f}s: they waited in turn for the free model"


def test_a_free_model_flapping_in_front_of_a_dead_reserve_is_not_an_alert_each_time():
    """The reserve out of credits for the day, the free model limited now and
    then: one 🚨 when the chain first went out, not a 🚨 and a ✅ per flap."""
    state = {"free": False}

    async def create(link, **kw):
        if link == FREE and state["free"]:
            return answered('{"ids": []}')
        raise api_error(402, {"error": {"message": "Insufficient credits"}})

    saved = cfg.llm_alert_after
    cfg.llm_alert_after = 2
    try:
        with chain_of(create, retry_min=0.01, retry_max=0.02) as alerts:
            async def flap():
                call = asyncio.create_task(llm._json_call(CHAIN, "s", "u"))
                await asyncio.sleep(0.12)
                state["free"] = True
                await asyncio.wait_for(call, 2)
                state["free"] = False

            async def go():
                for _ in range(4):
                    await flap()

            asyncio.run(go())
    finally:
        cfg.llm_alert_after = saved
    down = [text for text in alerts if "не отвечает" in text]
    assert len(down) == 1, alerts
    assert sum("снова отвечает" in text for text in alerts) == 1, "and one ✅ for it"


def test_a_request_one_model_refused_waits_for_a_reserve_that_is_briefly_out():
    """The free model will not take this batch — too long for it — and the
    reserve is on a 429 for a moment: the batch waits that moment out rather
    than go through to stage 2 unread."""
    calls = []
    state = {"paid_limited": True}

    async def create(link, **kw):
        calls.append(link)
        if link == FREE:
            raise api_error(400, {"error": {"message": "context length exceeded"}})
        if state["paid_limited"]:
            state["paid_limited"] = False
            raise api_error(429, {"error": {"message": "Rate limit exceeded"}},
                            {"Retry-After": "0.2"})
        return answered('{"ids": [0]}')

    saved = cfg.model_cheap
    cfg.model_cheap = CHAIN
    try:
        with chain_of(create, retry_min=0.05, retry_max=1.0):
            assert asyncio.run(llm.classify(["ищу разработчика", "мем"])) == [True, False], calls
    finally:
        cfg.model_cheap = saved
    assert calls.count(PAID) == 2, calls

    # Out for longer than one try: the refusal is raised, and the post is not
    # held for the whole of the reserve's outage.
    async def reserve_out(link, **kw):
        if link == FREE:
            raise api_error(400, {"error": {"message": "context length exceeded"}})
        raise api_error(402, {"error": {"message": "Insufficient credits"}})

    with chain_of(reserve_out, retry_min=0.05, retry_max=0.1):
        started = time.monotonic()
        try:
            asyncio.run(llm._json_call(CHAIN, "s", "u"))
        except openai.BadRequestError:
            pass
        else:
            raise AssertionError("nobody could take it")
        assert time.monotonic() - started < 2, "bounded, not the reserve's whole outage"


def test_a_free_model_that_refuses_everything_is_set_aside():
    """Up, and refusing every request — a model that takes no system role, say.
    The reserve answers each time, and used to be billed for all of it with
    nobody the wiser: after three in a row it is paused like a model that is
    down, which /status shows and the stretch on the reserve counts."""
    calls = []

    async def create(link, **kw):
        calls.append(link)
        if link == FREE:
            raise api_error(400, {"error": {"message": "System role not supported"}})
        return answered('{"ids": []}')

    with chain_of(create, retry_min=5, retry_max=5):
        async def go():
            for _ in range(5):
                await llm._json_call(CHAIN, "s", "u")

        asyncio.run(go())
        assert calls.count(FREE) == 3, "paused after the third, not asked for every call"
        assert paused() == [FREE] and llm.chain_state(CHAIN)[0]["error"] == "400"
        assert CHAIN in llm._on_reserve, \
            "and the reserve carrying it all is a stretch the admins will hear about"

    # The same for a free model that never answers in JSON.
    calls.clear()

    async def prose(link, **kw):
        calls.append(link)
        return answered("yes" if link == FREE else '{"ids": []}')

    with chain_of(prose, retry_min=5, retry_max=5):
        async def go():
            for _ in range(5):
                await llm._json_call(CHAIN, "s", "u")

        asyncio.run(go())
        assert calls.count(FREE) == 3 and paused() == [FREE], calls
        assert llm.chain_state(CHAIN)[0]["error"] == "не JSON"


def test_only_the_end_of_a_thought_is_sure_to_be_there():
    """Some templates open the <think> in the prompt: the answer holds only
    its end, and the draft inside the thought is not the answer."""
    thought = 'draft:\n```json\n{"ids": [5]}\n```\nno, wait</think>\n{"ids": [1]}'
    assert llm._loads(llm._content(answered(thought))) == {"ids": [1]}


def test_providers_come_from_both_their_variables_and_names_stay_unique():
    Link = config.Link
    assert "anthropic" not in cfg.providers, "a stray *_BASE_URL alone is nobody's provider"
    one = config.links("llm:nim:foo")[0]
    assert one == Link("llm", "nim:foo") and str(one) == "llm:nim:foo", \
        "a bare model that starts like a provider keeps its llm: prefix"
    assert config.link(str(one)) == one
    assert llm._gate(one).link == one
    llm._gates.clear()
    saved = cfg.model_cheap
    try:
        os.environ["GROQ_API_KEY"] = "g"
        for spec in ("groq:llama-3.1-8b-instant", "nmi:deepseek-ai/deepseek-v4.1-flash"):
            cfg.model_cheap = spec
            try:
                config.validate()
            except SystemExit as exc:
                assert "is no provider" in str(exc) and "_BASE_URL" in str(exc), exc
            else:
                raise AssertionError(f"{spec} would go to LLM_BASE_URL as a model name")
        for fine in ("llama3:8b", "qwen/qwen3.8-27b:free", "llm:nim:foo"):
            cfg.model_cheap = fine
            config.validate()
    finally:
        os.environ.pop("GROQ_API_KEY", None)
        cfg.model_cheap = saved
    shown = config.Provider("x", "https://user:pw@gw.example/v1?api-key=zz", "", 1.0).shown_url
    assert shown == "https://gw.example/v1", "no password or key reaches a chat"
