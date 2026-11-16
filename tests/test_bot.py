"""The operator's commands: /status, /help, /list, /bind, /last, /logs and the router.

Run through test_pipeline.py at the repo root.
"""

import asyncio
import functools
import logging
import os
import re
import time
from collections import Counter
from datetime import datetime

from src.tgparser.core import llm, logs, notify, pipeline, registry, store
from src.tgparser.core.config import cfg
from src.tgparser.delivery import telegram as bot
from src.tgparser.sources.reddit import adapter as reddit
from src.tgparser.sources.telegram import adapter as reader
from tests.helpers import (
    BOT_ORDER,
    ORDER,
    Msg,
    _real_answer_rich,
    args,
    balanced,
    post,
    subreddits,
)


def test_status_answers_the_question_that_used_to_need_ssh():
    """Every number /status prints comes from somewhere that already knew it —
    the point of the command is that nobody has to open journald to read them."""
    saved = dict(registry.health)
    registry.health.clear()
    try:
        registry.beat("reddit")
        broken = registry._state("mail")
        broken.update(started_at=time.time() - 3600, restarts=3,
                      error="IMAP4.error: AUTHENTICATIONFAILED")
        text = "\n".join(bot.status_lines())

        assert "reddit" in text and "mail" in text, "every supervised source is named"
        assert "перезапусков: 3" in text, "a source that keeps dying says how often"
        assert "AUTHENTICATIONFAILED" in text, "and why, without opening the log"
        assert "успешный опрос" in text, "the heartbeat is what tells quiet from dead"
        assert "DRY_RUN" in text, "the one setting that looks exactly like no orders"
        assert "очередь 0" in text, "queue depth comes from the pipeline itself"
        assert bot.BOT_TOKEN not in text and cfg.llm_api_key not in text, \
            "a secret must never reach a chat that outlives it"
        assert "BOT_TOKEN задан" in text, "only whether it is set"
        whole = "".join(bot.status_lines())
        assert balanced(whole) and "<details>" in whole, "the configuration is collapsed"
        assert "<mark>🧪" not in whole, "no banner while cards go out"

        # Collapsed, the configuration's "DRY_RUN: да" is out of sight: the
        # banner above it all is what says that no card is going out.
        import types as _types

        from aiogram.exceptions import TelegramBadRequest
        saved_dry, cfg.dry_run = cfg.dry_run, True
        try:
            whole = "".join(bot.status_lines())
        finally:
            cfg.dry_run = saved_dry
        assert 0 <= whole.find("<mark>🧪 DRY_RUN") < whole.find("<details>"), whole

        # And the real way out, refused as rich: the same words arrive as
        # text, in the topic the command was asked in, no tag left in them.
        sent = []

        async def refuse(*a, **kw):
            raise TelegramBadRequest(method=None, message="unknown method")

        async def keep(chat_id, thread_id, text, markup=None):
            sent.append((chat_id, thread_id, text))
            return object()

        saved_bot, saved_send = bot.bot, bot._send
        bot.bot, bot._send = _types.SimpleNamespace(send_rich_message=refuse), keep
        try:
            asyncio.run(_real_answer_rich(Msg(chat_id=-100, thread_id=5, topic=True), whole))
            asyncio.run(_real_answer_rich(Msg(chat_id=-100, thread_id=5, topic=False), "<p>x</p>"))
        finally:
            bot.bot, bot._send = saved_bot, saved_send
        (chat, thread, flat), plain_group = sent[0], sent[-1]
        assert (chat, thread) == (-100, 5) and plain_group[1] == 0, \
            "a topic's reply stays in it; a reply in a plain group is no topic"
        assert "🧪 DRY_RUN" in flat and "AUTHENTICATIONFAILED" in flat and "<li>" not in flat
    finally:
        registry.health.clear()
        registry.health.update(saved)


def test_the_log_buffer_keeps_one_line_per_record():
    """A traceback is dozens of lines and would push the rest of the tail out
    for nothing: what the bot has to answer is which error it was."""
    logs.setup()
    logs.BUFFER.clear()
    logging.getLogger("tgparser.sources.reddit.rss").warning("429 from reddit")
    try:
        raise ValueError("boom")
    except ValueError:
        logging.getLogger("tgparser.core.pipeline").exception("stage 2 died")

    assert len(logs.BUFFER) == 2, "the ring handler is installed by setup()"
    only_reddit = logs.tail("reddit")
    assert len(only_reddit) == 1 and "429 from reddit" in only_reddit[0]
    assert "sources.reddit.rss" in only_reddit[0], "the line says which module said it"
    trace = logs.tail("pipeline")[0]
    assert "ValueError: boom" in trace, "the exception survives"
    assert "\n" not in trace and "Traceback" not in trace, "the frames do not"
    assert set(logs.services()) == {"reddit", "pipeline"}
    assert logs.as_block(["<b>x"]) == "<pre>&lt;b&gt;x</pre>", "logs are escaped, not parsed"

    for i in range(logs.BUFFER_SIZE + 10):
        logging.getLogger("tgparser.core.llm").info("line %d", i)
    assert len(logs.BUFFER) == logs.BUFFER_SIZE, "the buffer is bounded"
    assert len(logs.tail("", 5)) == 5, "and the tail is the newest end of it"
    logs.BUFFER.clear()


def test_mail_command_says_why_it_is_empty():
    m = Msg()
    asyncio.run(bot.cmd_mail(m, args("")))
    assert "не включён" in m.replies[0], "an empty journal has two causes, and both are named"


def test_list_survives_a_wall_of_chats():
    """The only message the bot assembled and sent past _clip. Forty chats put
    it over 4096 characters, aiogram raised, and the command answered nothing.
    And a full list of subreddits is past one rich message's 500 blocks, so it
    comes in parts, the legend under the last."""
    for i in range(60):
        store.add_target(-100000 - i, 0, f"Чат с довольно длинным названием номер {i}")
    m = Msg()
    try:
        with subreddits(*(f"wallsub{i}" for i in range(reddit.MAX_SUBS))):
            saved = bot.describe_sources, bot.sources_legend
            source = reddit.RedditSource()
            bot.describe_sources = lambda: {"reddit": source.describe()}
            bot.sources_legend = lambda: {"reddit": source.legend()}
            try:
                asyncio.run(bot.cmd_list(m, args("")))
                only = Msg()
                asyncio.run(bot.cmd_list(only, args("reddit")))
                typo = Msg()
                asyncio.run(bot.cmd_list(typo, args("hackernews")))
            finally:
                bot.describe_sources, bot.sources_legend = saved
    finally:
        for i in range(60):
            store.remove_target(-100000 - i, 0)
    assert len(m.replies) == 3, "reddit in two parts, then the topics"
    for page in m.replies:
        # Rich: 32768 characters and 500 blocks — a list item and the
        # paragraph inside it are two.
        assert len(page) < 32768 and 2 * page.count("<li>") + 10 < 500, len(page)
        assert balanced(page), "a tag left open is a message Telegram refuses whole"
    everything = "\n".join(m.replies)
    assert "-100000" in everything, "a bound chat prints the id needed to unbind it"
    assert all(f"r/wallsub{i} " in everything for i in range(reddit.MAX_SUBS)), \
        "every subreddit on a full list, not the first forty-odd"
    assert "/remove r/имя" in everything, "and the legend under the list survives too"
    assert "Личные подписки" in m.replies[-1], "topics and subscriptions come last"
    assert m.replies[0].startswith("<h3>👽 Reddit"), "a platform opens its own message"
    assert " · 1/2</h3>" in m.replies[0] and m.replies[1].startswith("<h3>👽 Reddit") \
        and " · 2/2</h3>" in m.replies[1], "and the next part says it goes on"
    assert "/remove r/имя" not in m.replies[0] and "/remove r/имя" in m.replies[1], \
        "the legend once, under the last part"
    listed = [name for page in m.replies[:2] for name in re.findall(r"r/wallsub\d+", page)]
    assert len(listed) == len(set(listed)) == reddit.MAX_SUBS, "none twice"

    # Long lines split on characters before they reach LIST_ITEMS.
    wide = [f"{i:03d}" + "x" * 397 for i in range(100)]
    parts = bot._list_parts(wide)
    assert [len(p) for p in parts] == [73, 27] and sum(parts, []) == wide, \
        [len(p) for p in parts]
    assert all(sum(len(x) + 9 for x in p) <= bot.LIST_CHARS for p in parts)
    assert bot._list_parts([]) == [[]], "nothing still says it is empty"

    alone = "\n".join(only.replies)
    assert "r/wallsub0 " in alone and "Ветки" not in alone, "/list reddit is reddit alone"
    assert "Нет платформы" in typo.replies[0] and "reddit" in typo.replies[0], \
        "an unknown name says which ones there are"


def test_status_shows_the_drop_gate_as_it_runs():
    """A typo in DROP_REASONS is ignored by the gate, so /status showing the
    raw list reported a gate that was not there."""
    saved = cfg.drop_reasons, llm.DROP_REASONS
    cfg.drop_reasons = frozenset({"not-dev", "ad"})
    llm.DROP_REASONS = frozenset(x for x in cfg.drop_reasons if x in llm.REJECT_REASONS)
    try:
        admin = Msg(user_id=7)
        asyncio.run(bot.cmd_status(admin))
    finally:
        cfg.drop_reasons, llm.DROP_REASONS = saved
    assert "не доставляются: ad · не понял: not-dev" in admin.replies[0], admin.replies[0]


def test_a_command_tells_a_stranger_that_it_exists():
    """Every admin command used to exit through a bare `return`: from the other
    side that is indistinguishable from a typo."""
    stranger = Msg(user_id=999)
    asyncio.run(bot.cmd_status(stranger))
    assert "только для админов" in stranger.replies[0]

    admin = Msg(user_id=7)
    asyncio.run(bot.cmd_status(admin))
    assert "Статус" in admin.replies[0]


def test_help_names_every_command_and_works_in_a_group():
    text = bot.help_text(admin=True)
    for name, _ in bot.PUBLIC_COMMANDS + bot.ADMIN_COMMANDS:
        assert f"/{name}" in text, f"/{name} is offered in the menu but not in /help"
    assert "/status" not in bot.help_text(admin=False), "admin commands stay admin"

    group = Msg(user_id=7, chat_id=-1009, chat_type="supergroup")
    asyncio.run(bot.cmd_start(group, args(None)))
    assert "личк" in group.replies[0], "a group /start no longer answers with silence"
    assert 7 not in store.list_subscribers(), "and does not subscribe the group either"

    asyncio.run(bot.cmd_help(group))
    assert "Команды" in group.replies[-1], "help is the one справка a group has"
    assert balanced(bot.help_text(admin=True)) and balanced(bot.help_text(admin=False))


def test_text_link_sends_the_message_and_subscribes_nobody():
    """The card's text link is a signed `/start text_<id>_<sig>`. Whoever taps
    it in a group feed wants that one message — not every order in their DM
    from then on — and nobody gets one by counting ids up from one."""
    from aiogram import Bot
    from aiogram.types import Chat, Message, Update, User

    long = "Нужен бот & мини-апп 🚀. " + "Требования к боту 🔥. " * 400
    order_id = store.insert_order(
        "text link fixture", {"role": "Бот-разработчик"}, ["https://t.me/c/9/1"], text=long
    )
    bare = store.insert_order("text link fixture old", {"role": "Старый заказ"}, ["l"])
    signed = bot.text_ref(order_id)
    them = Msg(user_id=5151, chat_id=5151)
    for ref in (signed, bot.text_ref(bare), bot.text_ref(999999)):
        asyncio.run(bot.cmd_start(them, args(ref)))
    whole, old, gone = them.replies
    assert "Бот-разработчик" in whole and "бот &amp; мини-апп" in whole
    assert 'href="https://t.me/c/9/1"' in whole, "and where it was posted"
    assert len(whole.encode("utf-16-le")) // 2 <= 4096, \
        "a long post is cut to Telegram's limit even counted in UTF-16, emoji and all"
    assert whole.endswith("…"), "and says it was cut"
    assert "не сохранён" in old, "an order from before the text was kept says so"
    assert "не найден" in gone, "a signed link to a pruned order"

    forged = (f"text_{order_id}", f"{signed[:-1]}0" if signed[-1] != "0" else f"{signed[:-1]}1",
              f"text_{bare}_{signed.rsplit('_', 1)[1]}", "text_²_000000000000",
              "text_99999999999999999999_000000000000", "text_abc")
    them.replies.clear()
    for ref in forged:
        asyncio.run(bot.cmd_start(them, args(ref)))
    assert len(them.replies) == len(forged)
    assert all("не подходит" in reply for reply in them.replies), \
        "an unsigned, tampered or borrowed signature reads nothing, and never crashes"
    assert 5151 not in store.list_subscribers(), "a tap on a card is not a subscription"
    asyncio.run(bot.cmd_start(them, args(None)))
    assert 5151 in store.list_subscribers(), "a plain /start still subscribes"
    store.remove_subscriber(5151)

    # Once through the real dispatcher: that the deep link's argument reaches
    # the handler is the part that only breaks in production otherwise.
    answers = []

    class FakeBot(Bot):
        async def __call__(self, method, request_timeout=None):
            answers.append(getattr(method, "text", None))
            return True

    fake = FakeBot(token=os.environ["BOT_TOKEN"])
    user = User(id=5152, is_bot=False, first_name="Ops")

    async def tap():
        await bot.dp.feed_update(fake, Update(update_id=1, message=Message(
            message_id=1, date=datetime.now(), chat=Chat(id=5152, type="private"),
            from_user=user, text=f"/start {signed}",
        )))
        await fake.session.close()

    asyncio.run(tap())
    assert answers and "Бот-разработчик" in answers[0]
    assert 5152 not in store.list_subscribers()


def test_bind_promises_only_what_it_can_deliver():
    """"Привязано" used to mean "written down": the first card then failed and
    _send dropped the binding silently, so the feed simply never started."""
    refused = Msg(user_id=7, chat_id=-1002, chat_type="supergroup", thread_id=9, topic=True)

    async def no(chat_id, thread_id, text, markup=None):
        return None

    async def yes(chat_id, thread_id, text, markup=None):
        return object()

    saved = bot._send
    try:
        bot._send = no
        asyncio.run(bot.cmd_bind(refused, args("")))
        assert "Не привязано" in refused.replies[0]
        assert (-1002, 9) not in bot._destinations(), "nothing is written down on a refusal"

        bound = Msg(user_id=7, chat_id=-1002, chat_type="supergroup", thread_id=9, topic=True)
        bot._send = yes
        asyncio.run(bot.cmd_bind(bound, args("")))
        assert "Привязано" in bound.replies[0]
        assert (-1002, 9) in bot._destinations()

        moved = Msg(user_id=7, chat_id=-1002, chat_type="supergroup", thread_id=9, topic=True)
        asyncio.run(bot.cmd_bind(moved, args("Vacancies")))
        assert "Перепривязано" in moved.replies[0] and "заказы сюда больше не придут" \
            in moved.replies[0], "an orders topic never stops getting orders unannounced"
        assert bot._destinations("v") == [(-1002, 9)], "a topic carries one feed: moved"
        assert (-1002, 9) not in bot._destinations(), "and out of the orders' feed"

        typo = Msg(user_id=7, chat_id=-1003, chat_type="supergroup", thread_id=4, topic=True)
        asyncio.run(bot.cmd_bind(typo, args("vacancy")))
        assert "/bind vacancies" in typo.replies[0], "a word it does not know: how to say it"
        assert not store.list_targets() or all(t["chat_id"] != -1003 for t in store.list_targets())
    finally:
        bot._send = saved
        store.remove_target(-1002, 9)


def test_a_destination_that_is_gone_tells_the_admins():
    """The feed used to stop arriving in a group with no explanation anywhere
    but the log — and the alert must not chase its own tail doing it."""
    import types as _types

    from aiogram.exceptions import TelegramForbiddenError

    alerts = []

    async def refuse(chat_id, text, **_):
        raise TelegramForbiddenError(method=None, message="bot was kicked")

    async def catch(text):
        alerts.append(text)

    store.add_target(-100777, 5, "Ушедшая группа")
    saved_bot, saved_alert = bot.bot, bot.alert
    bot.bot = _types.SimpleNamespace(send_message=refuse)
    bot.alert = catch
    try:
        asyncio.run(bot._send(-100777, 5, "карточка"))
        assert alerts and "Отвалилась доставка" in alerts[0]
        assert (-100777, 5) not in bot._destinations(), "the dead destination is dropped"

        alerts.clear()
        asyncio.run(bot._send(-100777, 5, "карточка"))
        assert alerts == [], \
            "nothing was dropped this time, which is what stops alert() recursing"
    finally:
        bot.bot, bot.alert = saved_bot, saved_alert
        store.remove_target(-100777, 5)


def test_last_redraws_the_newest_orders():
    cards = []

    async def catch(chat_id, thread_id, text, markup=None):
        cards.append(text)
        return object()

    first = store.insert_order("n1", dict(ORDER, role="Самый старый"), ["https://t.me/a/1"])
    newest = store.insert_order("n2", dict(BOT_ORDER, reply="привет"), ["https://t.me/a/2"])
    store.pitch(newest, {"by": 5, "name": "Ops", "at": store.now()})
    saved = bot._send
    bot._send = catch
    try:
        m = Msg()
        asyncio.run(bot.cmd_last(m, args("2")))
    finally:
        bot._send = saved

    assert len(cards) == 2, "two asked for, two redrawn"
    assert "Telegram-ботов" in cards[-1], "the newest card ends up at the bottom"
    assert "📨 Отписано: Ops" in cards[-1] and "Отписано" not in cards[0], \
        "a redrawn card keeps its mark"
    assert store.last_orders(1)[0]["id"] > first, "and last_orders is newest first"


def test_logs_command_answers_even_with_an_empty_buffer():
    logs.setup()  # the service calls this at startup; nothing is buffered before it
    logs.BUFFER.clear()
    empty = Msg()
    asyncio.run(bot.cmd_logs(empty, args("reddit")))
    assert "Ничего не записано" in empty.replies[0]

    logging.getLogger("tgparser.sources.mail.adapter").warning("mailbox cycle failed")
    m = Msg()
    asyncio.run(bot.cmd_logs(m, args("mail 5")))
    assert "<pre>" in m.replies[0] and "mailbox cycle failed" in m.replies[0]
    assert len(m.replies[0]) <= 4096

    # The tail Telegram actually gets asked for. Thirty real error lines are
    # already over 4096, and the clip used to take `</pre>` off the end with
    # them: the send was refused whole and /logs answered nothing.
    for i in range(40):
        logging.getLogger("tgparser.sources.reddit.rss").warning(
            "reddit: giving up after 3 attempts: %s", "HTTP 429: " + "x" * 300
        )
    loud = Msg()
    asyncio.run(bot.cmd_logs(loud, args("reddit 30")))
    assert len(loud.replies[0]) <= 4096, "still inside the limit"
    assert loud.replies[0].endswith("</pre>"), "and still a block Telegram will parse"
    assert loud.replies[0].count("<pre>") == 1
    assert "строк: " in loud.replies[0], "the header counts what survived, not what was asked"
    logs.BUFFER.clear()


def test_the_log_answers_why_a_source_produced_nothing():
    """«Работает ли источник», «почему не работает», «что менять» — из /logs.

    Every stage used to keep its verdict to itself: a message the strict gate
    threw away, an order that opened a card, and a card that reached nobody all
    left the same trace in the log, which was none at all. /status only ever
    answered the first of the three, and only as "the poll came back".
    """
    logs.setup()
    logs.BUFFER.clear()
    source = reader.source_key(-1077)
    # Its own role and description: ORDER is already in the table from the tests
    # above, and a fuzzy duplicate would never reach the line being checked.
    fresh = dict(ORDER, role="Инженер наблюдаемости", stack=["logging"],
                 description="Нужно привести логи парсера к одному формату.")

    async def fake_parse(context, candidate, about=""):
        if candidate == "реклама курсов":
            return dict(fresh, tier="b", reject="ad", is_order=True)
        return dict(fresh, tier="a", reject=None, is_order=True)

    async def fake_draft(payload, text):
        return None

    saved = llm.parse, llm.draft_reply, notify.deliver, bot._destinations
    llm.parse, llm.draft_reply, notify.deliver = fake_parse, fake_draft, bot.deliver
    # Nothing bound and nobody subscribed: the state a fresh deployment is in,
    # and the one that looks exactly like "the sources found nothing today".
    bot._destinations = lambda tier="a": []
    try:
        asyncio.run(pipeline._handle(post(source, "1", "реклама курсов", "https://t.me/c/7/1")))
        asyncio.run(pipeline._handle(post(
            source, "2", "Нужен человек привести логи в порядок.", "https://t.me/c/7/2"
        )))
    finally:
        llm.parse, llm.draft_reply, notify.deliver, bot._destinations = saved

    tail = "\n".join(logs.tail("", 40))
    assert f"{source}: rejected as ad, not delivered" in tail, \
        "why it was thrown away, and which feed threw it"
    assert f"from {source} · tier a" in tail and "Инженер наблюдаемости" in tail, \
        "and what it found when it did find something"
    assert "reached no destination" in tail and "/bind" in tail, \
        "a card that went nowhere has to name the command that fixes it"
    assert all(line.count(source) <= 1 for line in logs.tail("", 40)), \
        "each line names the feed once — the logger name is the prefix already"
    logs.BUFFER.clear()


def test_a_report_the_server_will_not_take_still_arrives_as_text():
    """The rich report falls back to text, and the text path is HTML: a footer
    saying "/stats <ключ>" came back "can't parse entities", so nothing arrived."""
    import types as _types

    from aiogram.exceptions import TelegramBadRequest

    sent = []

    async def refuse(*a, **kw):
        raise TelegramBadRequest(method=None, message="unknown method")

    async def keep(chat_id, thread_id, text, markup=None):
        sent.append(text)
        return object()

    blocks = bot.render_platform_stats("reddit", "A & B", {"reddit:x": {"seen": 1}}, {}, {}, {})
    saved_bot, saved_send = bot.bot, bot._send
    bot.bot, bot._send = _types.SimpleNamespace(send_rich_message=refuse), keep
    try:
        asyncio.run(bot._send_rich(7, 0, blocks))
    finally:
        bot.bot, bot._send = saved_bot, saved_send
    assert "&lt;ключ&gt;" in sent[0] and "A &amp; B" in sent[0], sent
    assert "<ключ>" not in sent[0]

    # A full list of subreddits is well past one message: paged, not clipped, so
    # the line under the table — with the lost posts in it — still arrives.
    sent.clear()
    big = bot.render_platform_stats(
        "reddit", "Итоги",
        {f"reddit:sub{i}": {"seen": i + 1} for i in range(reddit.MAX_SUBS)},
        {"poll": 3, "gap": 1}, {}, {},
    )
    bot.bot, bot._send = _types.SimpleNamespace(send_rich_message=refuse), keep
    try:
        asyncio.run(bot._send_rich(7, 0, big))
    finally:
        bot.bot, bot._send = saved_bot, saved_send
    assert len(sent) > 1 and all(len(page) <= 4096 for page in sent), [len(p) for p in sent]
    everything = "\n".join(sent)
    assert all(f"reddit:sub{i}" in everything for i in range(reddit.MAX_SUBS))
    assert "посты потеряны · 1" in everything and "Один источник целиком" in sent[-1]

    # Rich HTML falls back the same way. Its lines come from the tags — a
    # newline is a space there — and every tag goes, entities and all.
    sent.clear()
    bot.bot, bot._send = _types.SimpleNamespace(send_rich_message=refuse), keep
    try:
        asyncio.run(bot._send_rich(7, 0, "<h3>A &amp; B</h3><ul><li>один</li><li><b>два</b><br>"
                                         "<code>x:1</code></li></ul><footer>/unblock &lt;ключ&gt;"
                                         "</footer>"))
    finally:
        bot.bot, bot._send = saved_bot, saved_send
    assert sent == ["A &amp; B\n• один\n• два\nx:1\n\n/unblock &lt;ключ&gt;"], sent
    assert bot._flat("<table><tr><th>a</th><th>b</th></tr><tr><td>1</td><td>2</td></tr></table>"
                     ) == "a · b\n1 · 2", "cells joined between, not after the last"


def test_router_sends_each_argument_to_its_own_source():
    """/add r/forhire used to reach the Telegram reader and come back "not
    found". The argument decides which source it is for."""
    class Chats:
        name = "telegram"

        def __init__(self):
            self.tried = Counter()

        async def add(self, ref):
            self.tried[ref] += 1
            if ref == "@boom":
                raise RuntimeError("boom")
            if ref.startswith("@down") or ref == "@flaky" and self.tried[ref] < 3:
                return registry.Later(f"later:{ref}")
            return f"tg:{ref}"

        async def drop(self, ref):
            return f"tg-:{ref}"

    class Mailbox:
        name = "mail"  # no add/drop at all: its forums are code

    subs, chats = reddit.RedditSource(), Chats()
    everything = [chats, subs, Mailbox()]
    for ref in ("r/forhire", "/r/forhire", "R/ForHire", "reddit:forhire",
                "https://old.reddit.com/r/forhire/", "www.reddit.com/r/forhire"):
        assert registry.owner(everything, ref) is subs, ref
    for ref in ("@forhire", "forhire", "t.me/+abcdef", "-1001234567890", "Фриланс / заказы",
                "r/forhire jobs mirror", "Reddit: вакансии"):
        assert registry.owner(everything, ref) is chats, ref
    assert registry.owner([subs], "@chat") is None, "nobody takes what is not theirs"
    assert "Не понимаю" in asyncio.run(registry.manage([subs], "add", "@chat"))
    assert asyncio.run(registry.manage(everything, "drop", "@chat")) == "tg-:@chat"

    saved, gap, retry_gap = bot.add_source, bot.ADD_GAP, bot.ADD_RETRY_GAP
    bot.add_source = functools.partial(registry.manage, everything, "add")
    bot.ADD_RETRY_GAP = 0
    try:
        m = Msg()
        asyncio.run(bot.cmd_add(m, args("@some_chat")))
        assert m.replies == ["tg:@some_chat"]
        usage = Msg()
        asyncio.run(bot.cmd_add(usage, args("")))
        assert "r/forhire" in usage.replies[0] and ".env" in usage.replies[0], \
            "the usage names both kinds, and says why forums are not one of them"
        blank = Msg()
        asyncio.run(bot.cmd_add(blank, args(" ,\n ")))
        assert "Использование" in blank.replies[0], "separators alone are no reference"

        # Fifteen chats used to be fifteen commands. A pasted list is one, and
        # a reference that blows up does not lose the answers for the others.
        bot.ADD_GAP = 0
        batch = Msg()
        asyncio.run(bot.cmd_add(batch, args("@a, @boom\n@a  t.me/b,\n")))
        assert len(batch.replies) == 2, "one note that it started, one report"
        report = batch.replies[1]
        assert report.count("tg:@a") == 1, "a repeated reference is added once"
        assert "ошибка: RuntimeError" in report and "tg:t.me/b" in report
        assert report.index("tg:@a") < report.index("RuntimeError") < report.index("tg:t.me/b")
        assert chats.tried["@boom"] == 1, "a crash is not a «not now»: it is not asked again"

        # Half of a pasted list of subreddits used to come back as a 429 to be
        # re-typed by hand. "Not now" is asked again; the error is what is left.
        retried = Msg()
        asyncio.run(bot.cmd_add(retried, args("@flaky @down @down2 @b @down3")))
        report = retried.replies[1]
        assert "tg:@flaky" in report and chats.tried["@flaky"] == 3, report
        assert f"later:@down Попыток: {bot.ADD_TRIES} за" in report, report
        assert chats.tried["@down"] == chats.tried["@down3"] == bot.ADD_TRIES
        assert chats.tried["@down2"] == 1 and "later:@down2\n" in report, \
            "after a reference used up its tries the next gets one, until one goes through"
        single = Msg()
        asyncio.run(bot.cmd_add(single, args("@down4")))
        assert len(single.replies) == 2 and "повторю сам" in single.replies[0], \
            "a single /add that has to wait says so rather than going quiet for minutes"
        assert single.replies[1].startswith(f"later:@down4 Попыток: {bot.ADD_TRIES}")

        # A hundred subreddits take hours: the report comes ten at a time, and
        # a part of it that cannot be sent costs none of the references after.
        class Refusing(Msg):
            async def answer(self, text, **kw):
                if "@c10<" in text:
                    raise RuntimeError("telegram is having a moment")
                await super().answer(text, **kw)

        many = Refusing()
        refs = [f"@c{i}" for i in range(21)]
        asyncio.run(bot.cmd_add(many, args(" ".join(refs))))
        parts = many.replies[1:]
        assert len(parts) == 2, parts
        assert "tg:@c9" in parts[0] and "@c10<" not in parts[0], parts[0]
        assert "tg:@c20" in parts[1], "the references after a refused part are still added"
        assert all(chats.tried[ref] == 1 for ref in refs)
    finally:
        bot.add_source, bot.ADD_GAP, bot.ADD_RETRY_GAP = saved, gap, retry_gap


def test_status_prints_what_each_platform_says_about_itself():
    saved_health, saved_vitals = dict(registry.health), bot.source_vitals
    registry.health.clear()
    bot.source_vitals = lambda: {"reddit": ["выдача на 31ч назад"], "ghost": ["никто не спросит"]}
    try:
        registry.beat("reddit")
        text = "\n".join(bot.status_lines())
        assert "<li>выдача на 31ч назад</li>" in text, "under reddit's own line"
        assert "никто не спросит" not in text, "only for a source that is supervised"
    finally:
        registry.health.clear()
        registry.health.update(saved_health)
        bot.source_vitals = saved_vitals
    assert registry.vitals([object(), reddit.RedditSource()]).keys() == {"reddit"}, \
        "vitals() is optional"
