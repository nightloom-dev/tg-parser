"""The operator's commands: /status, /help, /list, /last, /logs and the router.

Run through test_pipeline.py at the repo root.
"""

import ast
import asyncio
import functools
import json
import logging
import os
import pathlib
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
    MATCHED,
    ORDER,
    Msg,
    _real_answer_rich,
    args,
    balanced,
    card_readers,
    forget_users,
    patched,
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
    logging.getLogger("tgparser.sources.reddit.arctic").warning("429 from reddit")
    try:
        raise ValueError("boom")
    except ValueError:
        logging.getLogger("tgparser.core.pipeline").exception("stage 2 died")

    assert len(logs.BUFFER) == 2, "the ring handler is installed by setup()"
    only_reddit = logs.tail("reddit")
    assert len(only_reddit) == 1 and "429 from reddit" in only_reddit[0]
    assert "sources.reddit.arctic" in only_reddit[0], "the line says which module said it"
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
    m = Msg()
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
    assert len(m.replies) == 3, "reddit in two parts, then how many get cards"
    for page in m.replies:
        # Rich: 32768 characters and 500 blocks — a list item and the
        # paragraph inside it are two.
        assert len(page) < 32768 and 2 * page.count("<li>") + 10 < 500, len(page)
        assert balanced(page), "a tag left open is a message Telegram refuses whole"
    everything = "\n".join(m.replies)
    assert all(f"r/wallsub{i} " in everything for i in range(reddit.MAX_SUBS)), \
        "every subreddit on a full list, not the first forty-odd"
    assert "/remove r/имя" in everything, "and the legend under the list survives too"
    assert "Получают карточки" in m.replies[-1], "how many get cards comes last"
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
    assert "r/wallsub0 " in alone and "подписки" not in alone, "/list reddit is reddit alone"
    assert "Нет платформы" in typo.replies[0] and "reddit" in typo.replies[0], \
        "an unknown name says which ones there are"


def test_a_command_tells_a_stranger_that_it_exists():
    """Every admin command used to exit through a bare `return`: from the other
    side that is indistinguishable from a typo."""
    stranger = Msg(user_id=999)
    asyncio.run(bot.cmd_status(stranger))
    assert "только для админов" in stranger.replies[0]

    admin = Msg(user_id=7)
    asyncio.run(bot.cmd_status(admin))
    assert "Статус" in admin.replies[0]


def test_an_alert_says_whether_an_admin_got_it():
    """A source owes the admins what it lost until one of them has it, so the
    hook says whether one did. Telegram down, a message refused, an admin who
    blocked the bot: no, and the text goes to the log whole, since nobody
    read it. None of it raises: the caller was already reporting trouble."""
    import types as _types

    from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError

    async def down(*a, **kw):
        raise TelegramNetworkError(method=None, message="Request timeout error")

    async def refused(*a, **kw):
        raise TelegramBadRequest(method=None, message="Bad Request: chat not found")

    async def arrives(*a, **kw):
        return object()

    lines: list[str] = []
    keep = logging.Handler()
    keep.emit = lambda record: lines.append(record.getMessage())
    saved = bot.bot
    bot.log.addHandler(keep)
    try:
        for send, got in ((down, False), (refused, False), (arrives, True)):
            bot.bot = _types.SimpleNamespace(send_message=send)
            lines.clear()
            assert asyncio.run(bot.alert("🚨 r/lostsub: с 01.11 12:00 по 02.11 12:00")) is got, \
                send.__name__
            assert any("r/lostsub: с 01.11 12:00" in line for line in lines) is not got, \
                (send.__name__, lines)
        with patched(cfg, "dry_run", True):
            assert asyncio.run(bot.alert("x")) is True, "DRY_RUN's alerts go to the log, as asked"
    finally:
        bot.bot = saved
        bot.log.removeHandler(keep)


def test_an_alert_telegram_refuses_as_written_holds_nothing_up():
    """A text Telegram will never take as written — over 4096 characters, as
    the mail's list of DKIM signers on a busy day, or HTML it cannot parse —
    failed on every try and stayed owed at the head of the list, so no later
    alert of that source, or of the outbox, ever went (I1-008). It goes at
    once as escaped plain text, in pages, links kept; one Telegram takes in
    no form is logged whole and dropped. What stays owed is only what an
    admin may yet get: an admin who cannot be reached now."""
    import types as _types

    from aiogram.exceptions import TelegramBadRequest

    got: list[str] = []
    state = {"reachable": True, "plain": True}

    async def telegram(chat_id, text, **kw):
        if not state["reachable"]:
            raise TelegramBadRequest(method=None, message="Bad Request: chat not found")
        if len(text) > 4096:
            raise TelegramBadRequest(method=None, message="Bad Request: message is too long")
        if text.count("<b>") != text.count("</b>") or not state["plain"]:
            raise TelegramBadRequest(method=None, message="Bad Request: can't parse entities")
        got.append(text)
        return object()

    signers = "⚠️ <b>Почта: темы форума x.example не приняты</b>\n" + "\n".join(
        f"• signer{i}.example.com: {i}" for i in range(200))
    broken = '⚠️ <b>Доска A & B: <a href="https://example.org/job/1?a=1&amp;b=2">вакансия</a>'

    lines: list[str] = []
    keep = logging.Handler()
    keep.emit = lambda record: lines.append(record.getMessage())
    saved = bot.bot, notify.alert
    bot.bot, notify.alert = _types.SimpleNamespace(send_message=telegram), bot.alert
    bot.log.addHandler(keep)
    try:
        owed = notify.Owed()
        assert asyncio.run(owed.tell(signers)), "the long one went, as it could"
        assert len(got) == 2 and all(len(page) <= 4096 for page in got) and \
            "signer0." in got[0] and "signer199." in got[1] and "<b>" not in got[0], got
        got.clear()
        assert asyncio.run(owed.tell(broken)) and asyncio.run(owed.tell("✅ следующее")), \
            "nothing is held behind a text Telegram cannot parse"
        assert got == ["⚠️ Доска A &amp; B: вакансия (https://example.org/job/1?a=1&amp;b=2)",
                       "✅ следующее"], got

        with patched(bot, "_owed", notify.Owed(alone=True, send=lambda text: bot.alert(text))):
            got.clear()
            asyncio.run(bot._owed.tell(signers))
            asyncio.run(bot._owed.tell("🚨 и это"))
            assert not bot._owed and len(got) == 3 and got[-1] == "🚨 и это", \
                "nor behind one of the outbox's"

        with patched(notify, "AGAIN", (0,)):
            state["reachable"] = False
            assert not asyncio.run(owed.tell("🚨 потом")), "an admin out of reach keeps it owed"
            state["reachable"] = True
            assert asyncio.run(owed.tell()) and got[-1] == "🚨 потом", "and it goes once one is not"

        state["plain"] = False
        lines.clear()
        assert asyncio.run(owed.tell("🚨 никак")), "one taken in no form is dropped, not owed"
        assert any("🚨 никак" in line for line in lines), "and logged whole"
    finally:
        bot.bot, notify.alert = saved
        bot.log.removeHandler(keep)


def test_alerts_nobody_can_get_are_tried_less_often_and_logged_whole_once():
    """An admin who never opened the bot, or blocked it, can be out of reach
    for days. Each source's owed alerts were tried again at every poll and the
    outbox's every minute, each try an ERROR line with the alert whole, and a
    traceback for a chat Telegram knows nothing of (I2-010). Now a try that
    reaches nobody waits the next of notify.AGAIN before another, the last for
    as long as it lasts; a new alert is still tried at once; and only the
    first try logs an alert whole — the next say so in one line, with why."""
    import types as _types

    from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError

    tried, up = [], [False]

    async def alert(text):
        tried.append(text)
        return up[0]

    t = [1000.0]
    with patched(notify, "alert", alert):
        owed = notify.Owed(clock=lambda: t[0])
        assert not asyncio.run(owed.tell("🚨 a")) and tried == ["🚨 a"]
        t[0] += notify.AGAIN[0] - 1
        assert not asyncio.run(owed.tell()) and len(tried) == 1, "not before its wait"
        assert not asyncio.run(owed.tell("🚨 b")) and tried == ["🚨 a", "🚨 a"], \
            "a new one is tried at once, after what is owed"
        for wait in (*notify.AGAIN[1:], notify.AGAIN[-1], notify.AGAIN[-1]):
            t[0] += wait - 1
            before = len(tried)
            assert not asyncio.run(owed.tell()) and len(tried) == before, \
                f"each wait longer, up to the last: not before {wait}s"
            t[0] += 1
            assert not asyncio.run(owed.tell()) and len(tried) == before + 1, \
                f"and at {wait}s"
        up[0] = True
        t[0] += notify.AGAIN[-1]
        assert asyncio.run(owed.tell()) and tried[-2:] == ["🚨 a", "🚨 b"]
        up[0] = False
        assert not asyncio.run(owed.tell("🚨 c"))
        t[0] += notify.AGAIN[0]
        before = len(tried)
        asyncio.run(owed.tell())
        assert len(tried) == before + 1, "the waits start over once one got through"

    async def outbox_alerts() -> None:
        up[0] = False
        tried.clear()
        await bot._owed.tell("🚨 из очереди")
        await asyncio.sleep(0.15)
        assert len(tried) == 2, f"the outbox's: tried after the first wait, then the next: {tried}"
        up[0] = True
        await asyncio.sleep(0.7)
        assert len(tried) == 3 and not bot._owed, tried

    with patched(bot, "alert", alert), patched(notify, "AGAIN", (0.01, 0.5)), \
            patched(bot, "_owed", notify.Owed(alone=True, send=lambda text: bot.alert(text))):
        asyncio.run(outbox_alerts())

    async def nowhere(*a, **kw):
        raise TelegramBadRequest(method=None, message="Bad Request: chat not found")

    async def down(*a, **kw):
        raise TelegramNetworkError(method=None, message="Request timeout error")

    records: list[logging.LogRecord] = []
    keep = logging.Handler()
    keep.emit = records.append
    saved = bot.bot
    bot.log.addHandler(keep)
    try:
        for send, why in ((nowhere, "chat not found"), (down, "Request timeout error")):
            bot.bot = _types.SimpleNamespace(send_message=send)
            text = f"🚨 <b>Reddit: часть постов потеряна ({send.__name__})</b>\nr/lostsub: с 01.11"
            records.clear()
            assert not asyncio.run(bot.alert(text))
            assert not asyncio.run(bot.alert(text))
            assert all(r.exc_info is None for r in records), f"{send.__name__}: no traceback"
            first, again = (r.getMessage() for r in records)
            assert text in first and why in first, (send.__name__, first)
            assert "\n" not in again and "Reddit: часть постов потеряна" in again and why in again \
                and "r/lostsub" not in again, (send.__name__, again)
    finally:
        bot.bot = saved
        bot.log.removeHandler(keep)


def test_the_bot_s_kept_alerts_start_their_waits_over_once_one_got_through():
    """The outbox's alerts were kept by a copy of notify.Owed of their own,
    which kept its long wait after everything owed got through: a loss that
    then reached nobody waited out the old wait, up to an hour, where a
    source's would be tried again after a minute (R17-002)."""
    tried, up = [], [False]

    async def alert(text):
        tried.append(text)
        return up[0]

    async def go() -> None:
        await bot._owed.tell("🚨 1")
        await asyncio.sleep(0.4)
        up[0] = True
        await bot._owed.tell("🚨 2")
        assert tried[-2:] == ["🚨 1", "🚨 2"], tried
        up[0] = False
        await bot._owed.tell("🚨 3")
        await asyncio.sleep(0.3)
        assert tried.count("🚨 3") >= 2, f"tried again after the first wait, not the last: {tried}"

    with patched(bot, "alert", alert), patched(notify, "AGAIN", (0.05, 0.1, 3.0)), \
            patched(bot, "_owed", notify.Owed(alone=True, send=lambda text: bot.alert(text))):
        asyncio.run(go())


def test_an_outage_s_alerts_reach_the_admins_as_a_few_messages():
    """An outage longer than the outbox's backoff gives up on every card due,
    each with an alert of its own, and the keeper held them all: once
    Telegram was back the admins got dozens of «Не доставлено» in a row, one
    message each (R17-004). It holds the first few; the rest are logged whole
    and counted, and one more message says how many there were."""
    tried, up, lines = [], [False], []

    async def alert(text):
        tried.append(text)
        return up[0]

    keep = logging.Handler()
    keep.emit = lambda record: lines.append(record.getMessage())
    notify.log.addHandler(keep)
    try:
        with patched(notify, "alert", alert), patched(notify, "AGAIN", (0,)):
            owed = notify.Owed()
            for n in range(40):
                asyncio.run(owed.tell(f"⚠️ <b>Не доставлено</b> #{n}"))
            up[0] = True
            tried.clear()
            assert asyncio.run(owed.tell()) and not owed
    finally:
        notify.log.removeHandler(keep)
    kept, fold = tried[:-1], tried[-1]
    assert len(tried) <= 11 and kept == [f"⚠️ <b>Не доставлено</b> #{n}" for n in range(len(kept))], \
        f"the first few, oldest first: {tried}"
    assert str(40 - len(kept)) in fold and "в логе" in fold, f"and how many more: {fold}"
    assert all(any(f"#{n}" in line for line in lines) for n in range(len(kept), 40)), \
        "each of those whole in the log"


# What the code writes for something other than a reader: a model's prompt,
# the database's schema.
FOR_MACHINES = {"CLASSIFY_PROMPT", "PARSE_PROMPT", "SCHEMA"}


def _not_said(node) -> bool:
    """A part of the code whose strings no reader gets: a log line, an
    exception, a regular expression, a set of characters to strip, a prompt
    or a schema."""
    if isinstance(node, ast.Raise):
        return True
    if isinstance(node, ast.Assign):
        return any(isinstance(t, ast.Name) and t.id in FOR_MACHINES for t in node.targets)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        owner = node.func.value
        return (isinstance(owner, ast.Name) and owner.id in {"log", "logging", "re"}
                or node.func.attr in {"strip", "rstrip", "lstrip", "maketrans"})
    return False


def test_no_alert_says_a_long_dash():
    """No long dash in anything the bot says, to an admin too. test_ux and
    test_lang read the walk and texts*.py, and nothing read the alerts built
    in core/ and the adapters, where three of the models' had one (R16-004).
    What the admins read is Russian, so every statement of src/ that builds
    Russian words is held to it, wherever its text goes: the long dash in an
    English part of it too, as `_chain_note`'s «model — error»."""
    russian = re.compile("[а-яё]", re.I)
    found = []
    for path in sorted(pathlib.Path(bot.__file__).parents[1].rglob("*.py")):
        tree = ast.parse(path.read_text())
        docs = {id(node.body[0].value) for node in ast.walk(tree)
                if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef,
                                     ast.AsyncFunctionDef))
                and node.body and isinstance(node.body[0], ast.Expr)
                and isinstance(node.body[0].value, ast.Constant)}

        def strings(node):
            if _not_said(node):
                return
            if isinstance(node, ast.Constant) and isinstance(node.value, str) \
                    and id(node) not in docs:
                yield node
            for child in ast.iter_child_nodes(node):
                yield from strings(child)

        for statement in ast.walk(tree):
            if isinstance(statement, (ast.Assign, ast.AugAssign, ast.AnnAssign, ast.Return,
                                      ast.Expr)):
                said = list(strings(statement))
                if any(russian.search(s.value) for s in said):
                    found += [f"{path.name}:{s.lineno}: {s.value[:60]!r}"
                              for s in said if "—" in s.value]
    assert not found, "a long dash where the bot speaks, a plain «-» instead:\n" + "\n".join(
        sorted(set(found)))


def test_an_alert_whose_send_is_cut_off_stays_owed():
    """Both keepers took an alert off before sending it and put it back only
    when the send returned or raised an Exception: one cut off mid-send — the
    source switched off with /off, the process stopping — was gone, told to
    nobody (R17-002)."""

    async def slow(text):
        await asyncio.sleep(10)
        return True

    async def cut(tell) -> None:
        sending = asyncio.create_task(tell("🚨 в пути"))
        await asyncio.sleep(0.01)
        sending.cancel()
        try:
            await sending
        except asyncio.CancelledError:
            pass

    owed = notify.Owed()
    with patched(notify, "alert", slow):
        asyncio.run(cut(owed.tell))
    assert owed._texts == ["🚨 в пути"], f"a source's: {owed._texts}"
    with patched(bot, "alert", slow), \
            patched(bot, "_owed", notify.Owed(alone=True, send=lambda text: bot.alert(text))):
        asyncio.run(cut(bot._owed.tell))
        assert bot._owed._texts == ["🚨 в пути"], f"the outbox's: {bot._owed._texts}"


def test_help_names_every_command_and_works_in_a_group():
    text = bot.help_text(admin=True)
    for name, _ in bot.PUBLIC_COMMANDS + bot.ADMIN_COMMANDS:
        assert f"/{name}" in text, f"/{name} is offered in the menu but not in /help"
    assert "/status" not in bot.help_text(admin=False), "admin commands stay admin"

    group = Msg(user_id=7, chat_id=-1009, chat_type="supergroup")
    asyncio.run(bot.account.cmd_start(group, args(None)))
    assert "личк" in group.replies[0], "a group /start no longer answers with silence"
    assert store.user(-1009) is None, "and makes no user of the group either"

    asyncio.run(bot.cmd_help(group))
    assert "Команды" in group.replies[-1], "help is the one справка a group has"
    assert balanced(bot.help_text(admin=True)) and balanced(bot.help_text(admin=False))


def test_help_names_the_support_team_and_support_contact_replaces_it():
    """With SUPPORT_CONTACT unset, the team's own accounts; set, the
    usernames it names — bare, with an @ or as a t.me link — and nothing that
    would be a dead link."""
    saved = os.environ.pop("SUPPORT_CONTACT", None)
    try:
        assert bot.support_team() == list(bot.SUPPORT_TEAM) == ["x0Naezo", "unwinned"]
        text = bot.help_text(admin=False)
        assert "Напиши @x0Naezo или @unwinned - отвечает человек" in text, text
        assert balanced(text)
        os.environ["SUPPORT_CONTACT"] = "@feed_help, https://t.me/feed_two help@mail.ru"
        assert bot.support_team() == ["feed_help", "feed_two"]
        assert "Напиши @feed_help или @feed_two" in bot.help_text(admin=False)
        os.environ["SUPPORT_CONTACT"] = "help@mail.ru"
        assert bot.support_team() == list(bot.SUPPORT_TEAM), "no username: the team's own"
    finally:
        os.environ.pop("SUPPORT_CONTACT", None)
        if saved is not None:
            os.environ["SUPPORT_CONTACT"] = saved


def test_an_old_card_s_text_link_is_answered_and_subscribes_nobody():
    """Cards used to carry a signed `/start text_<id>_<sig>` link that sent the
    message an order was read from. Nothing sends it now, and a tap on one
    still in a chat says so instead of quietly subscribing whoever tapped:
    they wanted one message, not every order in their DM from then on."""
    from aiogram import Bot
    from aiogram.types import Chat, Message, Update, User

    order_id = store.insert_order(
        "text link fixture", {"role": "Бот-разработчик"}, ["https://t.me/c/9/1"],
        text="Нужен бот & мини-апп",
    )
    them = Msg(user_id=5151, chat_id=5151)
    for ref in (f"text_{order_id}_0123456789ab", "text_abc", "text_"):
        asyncio.run(bot.account.cmd_start(them, args(ref)))
    assert len(them.replies) == 3
    assert all("больше не работает" in reply for reply in them.replies), them.replies
    assert not any("мини-апп" in reply for reply in them.replies), "the text is not sent"
    assert store.user(5151) is None, "a tap on a card makes nobody a user"
    asyncio.run(bot.account.cmd_start(them, args(None)))
    assert store.user(5151) is not None, "a plain /start does"
    forget_users(5151)
    assert not hasattr(bot, "text_ref") and not hasattr(bot, "BOT_USERNAME"), \
        "nothing signs a link, and nothing learns the bot's name for one"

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
            from_user=user, text=f"/start text_{order_id}_0123456789ab",
        )))
        await fake.session.close()

    asyncio.run(tap())
    assert answers and "больше не работает" in answers[0]
    assert store.user(5152) is None


def test_there_are_no_group_feeds():
    """Cards go to the users' DMs and nowhere else: /bind and /unbind are
    gone from the commands, /help and the menu, and /status counts the users
    who get cards where it used to count the bound topics."""
    names = [name for name, _ in bot.PUBLIC_COMMANDS + bot.ADMIN_COMMANDS]
    assert "bind" not in names and "unbind" not in names
    assert not hasattr(bot, "cmd_bind") and not hasattr(store, "list_targets")
    text = bot.help_text(admin=True)
    assert "/bind" not in text and "ветк" not in text, "nor a word about topics"
    with card_readers(5150):
        assert bot._destinations(dict(MATCHED, tier="a")) == bot._destinations(
            dict(MATCHED, tier="v", section="vacancy")) == [5150], \
            "orders and vacancies alike, to a user who wants both"
        admin = Msg(user_id=7)
        asyncio.run(bot.cmd_status(admin))
        assert "Получают карточки: 1" in admin.replies[0] and "Привяз" not in admin.replies[0]
        assert "некуда идти" not in admin.replies[0]
    saved = store.active_users
    store.active_users = lambda: []
    try:
        lonely = Msg(user_id=7)
        asyncio.run(bot.cmd_status(lonely))
    finally:
        store.active_users = saved
    assert "карточкам некуда идти: /start" in lonely.replies[0], \
        "nobody subscribed is every card sent nowhere, and /status says so"


def test_last_redraws_the_newest_orders():
    cards = []

    async def catch(chat_id, thread_id, text, markup=None):
        cards.append((text, next(b.text for row in markup.inline_keyboard for b in row
                                 if b.callback_data)))
        return object()

    first = store.insert_order("n1", dict(ORDER, role="Самый старый"), ["https://t.me/a/1"])
    newest = store.insert_order("n2", dict(BOT_ORDER), ["https://t.me/a/2"])
    store.mark(newest, 7, True)
    store.mark(first, 5, True)
    saved = bot._send
    bot._send = catch
    try:
        m = Msg()
        asyncio.run(bot.cmd_last(m, args("2")))
    finally:
        bot._send = saved
        store.mark(newest, 7, False)
        store.mark(first, 5, False)

    assert len(cards) == 2, "two asked for, two redrawn"
    assert "Telegram-ботов" in cards[-1][0], "the newest card ends up at the bottom"
    assert [button for _, button in cards] == ["📨 Отписал", "✅ Отписал"], \
        "a redrawn card keeps the admin's own mark, and shows nobody else's"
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
        logging.getLogger("tgparser.sources.reddit.arctic").warning(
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

    async def fake_parse(context, candidate, about="", title_only=False):
        if candidate == "реклама курсов":
            return dict(fresh, tier="b", reject="ad", is_order=True)
        return dict(fresh, tier="a", reject=None, is_order=True)

    told = []

    async def catch(text):
        told.append(text)
        return True

    saved = llm.parse, notify.deliver, bot._destinations, bot.alert, bot._unsent_told
    llm.parse, notify.deliver, bot.alert, bot._unsent_told = fake_parse, bot.deliver, catch, None
    # Nobody subscribed: the state a fresh deployment is in, and the one that
    # looks exactly like "the sources found nothing today".
    bot._destinations = lambda payload: []
    try:
        asyncio.run(pipeline._handle(post(source, "1", "реклама курсов", "https://t.me/c/7/1")))
        asyncio.run(pipeline._handle(post(
            source, "2", "Нужен человек привести логи в порядок.", "https://t.me/c/7/2"
        )))
    finally:
        llm.parse, notify.deliver, bot._destinations, bot.alert, bot._unsent_told = saved
    assert len(told) == 1 and "/start" in told[0], "and the admins hear it, not only the log"

    tail = "\n".join(logs.tail("", 40))
    assert f"{source}: rejected as ad, not delivered" in tail, \
        "why it was thrown away, and which feed threw it"
    assert f"from {source} · tier a" in tail and "Инженер наблюдаемости" in tail, \
        "and what it found when it did find something"
    assert "reached no user" in tail and "/start" in tail, \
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


def test_off_and_on_switch_a_platform_from_the_bot():
    """/off stops reading a platform with no deploy and /on reads it again.
    /status says it is off before anything else, so a source switched off
    and forgotten does not pass for a quiet week."""
    saved_names, saved_health = bot.source_names, dict(registry.health)
    bot.source_names = lambda: ["telegram", "reddit"]
    registry.health.clear()
    admin, stranger = Msg(user_id=7), Msg(user_id=5)
    try:
        registry.beat("telegram")
        registry.beat("reddit")
        asyncio.run(bot.cmd_off(stranger, args("reddit")))
        assert "только для админов" in stranger.replies[0] and registry.is_on("reddit")

        asyncio.run(bot.cmd_off(admin, args("")))
        listing = admin.replies[-1]
        assert "/off reddit" in listing and "/off telegram" in listing, listing

        asyncio.run(bot.cmd_off(admin, args("Reddit")))
        assert admin.replies[-1].startswith("⏸ Источник 👽 Reddit выключен"), admin.replies[-1]
        assert "/on reddit" in admin.replies[-1] and "деплой" in admin.replies[-1]
        assert not registry.is_on("reddit") and store.source_off("reddit")["by_name"] == "User 7"

        asyncio.run(bot.cmd_off(admin, args("reddit")))
        assert "уже выключен" in admin.replies[-1] and "User 7" in admin.replies[-1]
        asyncio.run(bot.cmd_on(admin, args("")))
        assert "⏸ 👽 Reddit - выключен" in admin.replies[-1] and "/on reddit" in admin.replies[-1]

        whole = "".join(bot.status_lines())
        assert balanced(whole)
        assert 0 <= whole.find("<mark>⏸ Выключен источник reddit") < whole.find("<h4>"), \
            "said above everything, like DRY_RUN"
        assert "⏸ <b>reddit</b> · выключен" in whole and "🟢 <b>telegram</b>" in whole

        asyncio.run(bot.cmd_off(admin, args("telegram")))
        assert "не осталось" in admin.replies[-1], "nothing left to read is said once, there"
        asyncio.run(bot.cmd_on(admin, args("telegram")))
        assert admin.replies[-1].startswith("▶️ Источник 💬 Telegram включён")
        asyncio.run(bot.cmd_on(admin, args("telegram")))
        assert "и так включён" in admin.replies[-1]

        asyncio.run(bot.cmd_off(admin, args("hn")))
        assert "не подключён" in admin.replies[-1] and "SOURCES" in admin.replies[-1], \
            "a platform this host does not read is .env's, not the command's"
        asyncio.run(bot.cmd_off(admin, args("vk")))
        assert "Нет источника «vk»" in admin.replies[-1] and "telegram, reddit" in admin.replies[-1]
        assert all(registry.is_on(name) for name in ("hn", "vk", "telegram"))
    finally:
        store.switch_source("reddit", None)
        store.switch_source("telegram", None)
        bot.source_names = saved_names
        registry.health.clear()
        registry.health.update(saved_health)


# --- a feed's country (/geo) ---------------------------------------------------

def test_a_feed_s_country_covers_the_posts_that_name_none():
    """/geo's country goes to a post from the feed only where the post named
    none: «Hiring a Python dev, DM me» from r/daily_techjobs_india is India's,
    and so kept from a user who left India out; a post that names its own
    country keeps it, and another feed's post is left as it was."""
    from src.tgparser.core import match, users
    from src.tgparser.core.models import Post
    from tests.helpers import gibberish, wired

    feed, other = "geotest:india", "geotest:world"
    said = {"named": "US", "unnamed": None, "elsewhere": None, "injected": None, "given": None}

    async def parse(context, text, about="", title_only=False):
        kind = text.split()[0]
        return {"is_order": True, "reject": None, "tier": "a", "section": "order",
                "title": f"Заказ {kind}", "stack": [], "description": f"нужен {text}",
                "niches": {"dev": []}, "country": said[kind],
                **({"country_from": "feed"} if kind == "injected" else {})}

    store.set_feed_country(feed, "IN", 7, "User 7")
    sent: list = []
    try:
        with patched(llm, "parse", parse), wired(sent):
            for n, (kind, source) in enumerate((("unnamed", feed), ("named", feed),
                                                ("elsewhere", other), ("injected", other),
                                                ("given", feed))):
                asyncio.run(pipeline._handle(Post(
                    source=source, external_id=kind, text=f"{kind} {gibberish(900 + n)}"
                    + (" реклама в ВК" if kind == "given" else ""),
                    url=f"https://example.invalid/{kind}")))
        payloads = {p["title"].split()[1]: p for p in
                    (json.loads(store.get_order(i)["payload"]) for i in sent)}
        assert (payloads["unnamed"]["country"], payloads["unnamed"]["country_from"]) == \
            ("IN", "feed")
        assert payloads["named"]["country"] == "US" and "country_from" not in payloads["named"]
        assert (payloads["given"]["country"], payloads["given"]["country_from"]) == \
            ("RU", "signs"), "what the post gives away is nearer than where it was posted"
        assert payloads["elsewhere"]["country"] is None
        assert "country_from" not in payloads["injected"], "the answer cannot say where it is from"
        no_india = users.Settings(sections=["order"], niches={"dev": users.ALL})
        users.set_market(no_india, users.market("IN"), True)
        assert match.why_not(no_india, payloads["unnamed"]) == "country"
        assert match.fits(no_india, payloads["named"])
    finally:
        store.set_feed_country(feed, None)


def test_a_feed_s_country_is_learned_from_its_own_posts():
    """Nobody has to set a country for a chat: once five of its people have
    given one away, and most of them the same, its silent Cyrillic posts are
    from there. One ad posted daily is one person, an English post is nobody's,
    and /geo is above it: a country, «-» for none, «auto» to learn again."""
    from src.tgparser.core import facts
    from src.tgparser.core.models import Post

    vk, silent = "реклама в ВК", "нужен дизайнер на лендинг"
    people = [(str(n), vk, None) for n in range(5)]
    assert facts.country_of_feed(people) == "RU"
    assert facts.country_of_feed(people[:4] + [("0", vk, None)] * 50) is None, "four people"
    assert facts.country_of_feed([*people, ("7", silent, None)]) == "RU", "silence is no vote"
    assert facts.country_of_feed([*people, ("7", silent, "UA"), ("8", silent, "UA")]) == "", \
        "five of seven is not one country"
    assert facts.country_of_feed([(str(n), "Python dev, wildberries.ru", "RU")
                                  for n in range(9)]) is None, "no Cyrillic, nothing to learn"
    assert facts.country_of_feed([(str(n), silent, "DE") for n in range(9)]) == "", \
        "a country only its name gives away is no guess for the silent"

    feed = "geotest:learned"

    def country(text: str) -> str | None:
        return asyncio.run(pipeline._feed_country(Post(
            source=feed, external_id="x", text=text, url="https://example.invalid/x")))

    def geo(text: str) -> str:
        m = Msg()
        asyncio.run(bot.cmd_geo(m, args(text)))
        return m.replies[-1]

    with patched(bot, "source_titles", lambda: {feed: "Чат"}):
        try:
            assert country(silent) is None
            for n in range(5):
                pipeline._open(Post(source=feed, external_id=str(n), text=vk,
                                    url=f"https://example.invalid/{n}", author_id=str(n)))
            assert country(silent) is None, "looked at already today"
            pipeline._learned.clear()
            assert country(silent) == "RU" and country("Need a designer") is None
            assert "RU" in geo("") and "по его постам" in geo("")

            assert "- UA" in geo("Чат UA")
            assert asyncio.run(pipeline.learn_country(feed)) == "UA", "the admin's stays"
            assert country("Need a designer") == "UA", "and is for all its posts"
            assert "страна снята" in geo("Чат -")
            pipeline._learned.clear()
            assert country(silent) is None, "none, whatever the posts say"
            assert "Сейчас - RU" in geo("Чат auto") and country(silent) == "RU"
            assert "- RU" in geo("Чат RU") and "по его постам" not in geo("")
        finally:
            store.set_feed_country(feed, None)
            pipeline._learned.clear()
            store.conn().execute("DELETE FROM journal WHERE source = ?", (feed,))
            store.conn().commit()


def test_geo_sets_a_feed_s_country_by_any_name_list_shows():
    """/geo finds a feed as /list names it — r/sub, its key, a chat's title
    or id — sets, changes and takes away its country, says which feeds share
    a title rather than guess, and /list shows the countries under their
    platform."""
    titles = {"reddit:Daily_TechJobs_India": "r/Daily_TechJobs_India",
              "telegram:-1001": "Вакансии Ташкент", "telegram:-1002": "Вакансии  Ташкент"}

    def geo(text: str, who: int = 7) -> str:
        m = Msg(user_id=who)
        asyncio.run(bot.cmd_geo(m, args(text)))
        return m.replies[-1]

    with patched(bot, "source_titles", lambda: dict(titles)):
        try:
            assert "Ни у одного источника" in geo("")
            assert "только для админов" in geo("r/daily_techjobs_india IN", who=999)
            assert "Daily_TechJobs_India - IN" in geo("r/daily_techjobs_india IN")
            assert store.feed_country("reddit:Daily_TechJobs_India") == "IN"
            assert "и так IN" in geo("reddit:daily_techjobs_india in")
            assert "- US" in geo("r/Daily_TechJobs_India usa"), "a name a model writes too"
            assert store.feed_country("reddit:Daily_TechJobs_India") == "US"
            assert "не страна" in geo("r/daily_techjobs_india india1")
            for nowhere in ("EU", "XX"):
                assert "не страна" in geo(f"r/daily_techjobs_india {nowhere}"), \
                    "two letters no user's exclusion could ever match"
            for link in ("/r/daily_techjobs_india/",
                         "https://www.reddit.com/r/Daily_TechJobs_India/"):
                assert "и так US" in geo(f"{link} US"), "a subreddit as /add takes it"
            assert "Нет источника" in geo("r/nosuch IN")
            assert "несколько источников" in geo("Вакансии Ташкент UZ")
            assert store.feed_country("telegram:-1001") is None, "nothing set on a guess"
            assert "- UZ" in geo("-1001 UZ") and "- KZ" in geo("telegram:-1002 KZ")
            assert "Использование" in geo("IN")
            listed = geo("")
            assert "Страна источника (3)" in listed and "<code>telegram:-1002</code>" in listed

            saved = bot.describe_sources, bot.sources_legend
            bot.describe_sources = lambda: {"telegram": ["Вакансии Ташкент"], "reddit": []}
            bot.sources_legend = lambda: {}
            try:
                m = Msg()
                asyncio.run(bot.cmd_list(m, args("telegram")))
            finally:
                bot.describe_sources, bot.sources_legend = saved
            assert "Страна источника (/geo): Вакансии Ташкент UZ" in m.replies[0], m.replies[0]
            assert "Daily_TechJobs_India" not in m.replies[0], "another platform's feed"

            assert "страна снята" in geo("r/daily_techjobs_india -")
            assert "и так снята" in geo("r/daily_techjobs_india -")
            assert "без страны" in geo("")
            del titles["telegram:-1001"]
            assert "источник удалён" in geo(""), "a removed feed's country stays, said so"
            assert "страна снята" in geo("telegram:-1001 -"), "and can be taken away by its key"
        finally:
            for source in list(store.feed_countries()):
                store.set_feed_country(source, None)
