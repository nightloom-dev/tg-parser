"""Blocking an author: the block, its button, /blocked, /unblock and /block.

Run through test_pipeline.py at the repo root.
"""

import asyncio
import json
import os
from datetime import datetime

from src.tgparser.core import config, dedup, llm, pipeline, store
from src.tgparser.core.config import cfg
from src.tgparser.core.models import Post
from src.tgparser.delivery import telegram as bot
from src.tgparser.delivery import texts
from src.tgparser.sources.hn import adapter as hn
from src.tgparser.sources.mail import adapter as mail
from src.tgparser.sources.reddit import adapter as reddit
from src.tgparser.sources.reddit import arctic
from src.tgparser.sources.telegram import adapter as reader
from tests.helpers import (
    ARCHIVED,
    BOT_ORDER,
    HN_FREELANCER,
    HN_ORDER,
    HN_STORY,
    NICHED,
    ORDER,
    OTHER,
    SHOP_ORDER,
    Msg,
    _restart,
    _settle,
    args,
    balanced,
    drain,
    gibberish,
    journalled,
    judge,
    letter,
    post,
    provider,
    queued,
    quick_pipeline,
    wired,
)


def test_every_platform_names_whom_a_block_would_block():
    """«Блок» is keyed by whoever wrote the post as its platform tells people
    apart — never by the name on the card, which two people can share and a
    bot changes at will."""
    import types as _types

    chat = {"tg_id": -1001234}

    def sent(sender):
        return _types.SimpleNamespace(sender_id=sender)

    assert reader._sender_id(chat, sent(4242)) == "4242"
    assert reader._sender_id(chat, sent(-1001234)) is None, \
        "a channel's own post: blocking the chat itself is /remove"
    assert reader._sender_id(chat, sent(None)) is None and reader._sender_id(chat, object()) is None
    assert Post(source="telegram:-1001234", external_id="1", text="x", url="l",
                author="@spam", author_id="4242").author_key == "telegram:4242", \
        "one key across every chat of the platform"
    assert post("telegram:-1", "1", "x", "l", "@spam").author_key is None, "a name alone is no key"

    entry = arctic.row(ARCHIVED[0])
    assert reddit.normalize(entry).author_key == "reddit:someclient"
    assert reddit.normalize(dict(entry, author="SomeClient")).author_key == "reddit:someclient", \
        "reddit's names are case-insensitive"
    assert reddit.normalize(dict(entry, author="[deleted]")).author_key is None, \
        "a deleted account is everybody's"

    assert hn.normalize(HN_ORDER, HN_FREELANCER, HN_STORY["title"]).author_key == "hn:fnmnlmusic"

    assert mail.examine(letter())[2][0].author_key == "mail:n8n/acme_ops"
    assert mail.examine(letter(x_discourse_sender="ACME_Ops"))[2][0].author_key == "mail:n8n/acme_ops"
    assert mail.examine(letter(x_discourse_sender=None))[2][0].author_key is None


def test_a_blocked_author_is_never_read():
    """A blocked author's posts stop at the door — claimed, so they are not
    offered again, counted and journalled, never queued. One queued before the
    block never reaches stage 2. Everybody else is read as before, and an order
    remembers whose post it was, for the card's «Блок»."""
    feed = "blocktest:feed"
    spam_key, client_key = "blocktest:666", "blocktest:777"
    asked: list[str] = []

    def by(ext: str, author_id: str | None, text: str | None = None) -> Post:
        return Post(source=feed, external_id=ext, text=text or f"нужен {gibberish(sum(map(ord, ext)))}",
                    url=f"https://t.me/c/77/{ext}", author=f"@{author_id or 'anon'}",
                    author_id=author_id)

    async def create(**kw):
        if kw["messages"][0]["content"] != llm.CLASSIFY_PROMPT:
            asked.append(kw["messages"][1]["content"])
        return judge(kw)

    def counted(kind: str) -> int:
        today = store.day()
        return store.stats_between(today, today).get(feed, {}).get(kind, 0)

    early = by("early", "666", "нужен бот-спамер " + gibberish(401))
    sent = []

    async def go():
        drain()
        assert await pipeline.sink(early), "queued before anybody blocked its author"
        mark = {"name": "@666", "by": 7, "by_name": "Admin", "at": store.now(), "order_id": None}
        assert store.block(spam_key, mark) is True
        assert store.block(spam_key, dict(mark, by=8)) is False and \
            store.blocked(spam_key)["by"] == 7, "a second block does not take the first one's place"
        assert store.blocked(None) is None, "no author, no block"

        assert await pipeline.sink(by("late", "666")) is True, "new to the ledger"
        assert await pipeline.sink(by("late", "666")) is False, "and never offered again"
        assert [row["external_id"] for row in queued(feed)] == ["early"], "never queued"
        assert await pipeline.sink(by("client", "777"))
        assert await pipeline.sink(by("nobody", None)), "a post nobody can be told apart by is read"

        worker = asyncio.create_task(pipeline.run())
        await _settle(lambda: not queued(feed))
        await _restart(worker)

    with provider(create), quick_pipeline(), wired(sent):
        asyncio.run(go())
    try:
        late = journalled(feed, "late")
        assert (late["outcome"], late["note"]) == ("blocked", spam_key), "at the door"
        assert (journalled(feed, "early")["outcome"], journalled(feed, "early")["note"]) == \
            ("blocked", spam_key), "and the queued one when its turn came, alike"
        assert not any("бот-спамер" in text for text in asked), "stage 2 is never billed for it"
        assert counted("blocked") == 2 and counted("seen") == 3, \
            "blocked at the door is no post read; one queued before the block was"
        assert journalled(feed, "client")["outcome"] == "order"
        assert len(sent) == 2, "the client's order and the anonymous one, nothing of the bot's"
        orders = {json.loads(store.get_order(i)["payload"]).get("author", {}).get("key"): i
                  for i in sent}
        assert set(orders) == {client_key, None}, "an order remembers whose post it was"
        assert json.loads(store.get_order(orders[client_key])["payload"])["author"] == \
            {"key": client_key, "name": "@777"}
        assert store.orders_by(client_key) == [orders[client_key]]

        assert store.block(spam_key, None) is True and store.block(spam_key, None) is False
        assert asyncio.run(pipeline.sink(by("after", "666"))), "a lifted block reads them again"
        assert [row["external_id"] for row in queued(feed)] == ["after"]
    finally:
        drain()
        store.block(spam_key, None)
        store.conn().execute("DELETE FROM stats WHERE source = ?", (feed,))
        store.conn().commit()


def test_a_block_lands_on_posts_already_on_their_way_through_stage_2():
    """A bot's burst: eight copies past stage 1 together, five being read and
    three waiting for a slot, when the admin blocks it on the first card. None
    becomes a card or a link on one, and the three waiting are never billed."""
    feed, key = "blockrace:feed", "blockrace:666"
    started, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def parse(context, text, about="", title_only=False):
        calls.append(text)
        if len(calls) == 5:
            started.set()
        await release.wait()
        return {"is_order": True, "reject": None, "tier": "a", "title": f"Спам {text}",
                "stack": ["django"], "description": f"нужен сайт {text}"}

    sent = []

    async def go():
        posts = [Post(source=feed, external_id=str(i), text=f"спам {gibberish(500 + i)}",
                      url=f"https://t.me/c/88/{i}", author="@bot", author_id="666")
                 for i in range(8)]
        tasks = [asyncio.create_task(pipeline._handle(p)) for p in posts]
        await asyncio.wait_for(started.wait(), 5)
        store.block(key, {"name": "@bot", "by": 7, "at": store.now()})
        release.set()
        await asyncio.gather(*tasks)
        return posts

    # A semaphore that had to make somebody wait belongs to that loop for good,
    # and every check runs in a loop of its own.
    saved = llm.parse, pipeline._parse_slots
    llm.parse, pipeline._parse_slots = parse, asyncio.Semaphore(5)
    try:
        with wired(sent):
            posts = asyncio.run(go())
        assert sent == [] and store.orders_by(key) == [], "no card, no order"
        assert len(calls) == 5, "the three still waiting for a slot are never read"
        assert {journalled(feed, p.external_id)["outcome"] for p in posts} == {"blocked"}
        today = store.day()
        assert store.stats_between(today, today)[feed]["blocked"] == 8
    finally:
        llm.parse, pipeline._parse_slots = saved
        store.block(key, None)
        store.conn().execute("DELETE FROM stats WHERE source = ?", (feed,))
        store.conn().commit()


def test_stage_2_cannot_choose_whom_a_block_blocks():
    """The author is the post's, always: an answer that brings an `author` of
    its own — a prompt injected into the post — must not put an arbitrary
    account behind an admin's tap."""
    feed = "blockinject:feed"
    injected = {"key": "telegram:12345", "name": "@victim"}

    async def parse(context, text, about="", title_only=False):
        return {"is_order": True, "reject": None, "tier": "a", "title": f"Заказ {text}",
                "stack": [], "description": f"нужен {text}", "author": injected}

    sent = []
    saved = llm.parse
    llm.parse = parse
    try:
        with wired(sent):
            asyncio.run(pipeline._handle(Post(
                source=feed, external_id="anon", text=gibberish(601), url="https://t.me/c/89/1")))
            asyncio.run(pipeline._handle(Post(
                source=feed, external_id="own", text=gibberish(602), url="https://t.me/c/89/2",
                author="@client", author_id="777")))
        authors = [json.loads(store.get_order(i)["payload"]).get("author") for i in sent]
        assert authors == [None, {"key": "blockinject:777", "name": "@client"}], authors
        assert store.orders_by(injected["key"]) == []
    finally:
        llm.parse = saved


def test_a_blocked_author_s_card_takes_no_reposts():
    """A bot that copied a real order got the card; once it is blocked, the
    client posting the same order is a card of its own, not a link on the
    bot's."""
    key = "reddit:copycat"
    norm = dedup.normalize({"role": "Копирайтер блоков", "description": gibberish(700, 20)})
    text_hash = dedup.fingerprint("заказ, который бот скопировал слово в слово")
    stolen = store.insert_order(
        norm, dict(SHOP_ORDER, **NICHED, author={"key": key, "name": "u/copycat"}), ["l"],
        text_hash)
    assert dedup.match(norm, text_hash) == (stolen, "hash", 1.0)
    store.block(key, {"name": "u/copycat", "by": 7, "at": store.now()})
    try:
        assert store.order_by_hash(text_hash, cfg.dedup_window) is None
        assert dedup.match(norm, text_hash) is None, "neither the hash nor the fuzzy match"
        assert stolen not in [r["id"] for r in store.recent_orders(cfg.dedup_window)]
    finally:
        store.block(key, None)
    assert dedup.match(norm, text_hash) == (stolen, "hash", 1.0), "lifted, it is a card again"
    assert store.order_by_hash(text_hash, cfg.dedup_window) == stolen
    # Out of every later check's way.
    store.conn().execute("UPDATE orders SET text_hash = NULL, norm = 'x' WHERE id = ?", (stolen,))
    store.conn().commit()


def test_a_card_offers_a_block_only_when_it_knows_whom():
    """«Блок» is an admin's: on an admin's own card, next to «Отписал», and
    only when the order knows its author. A user's card says nothing of
    blocks, neither the button nor who blocked."""
    author = {"key": "telegram:4242", "name": "@spam"}
    last = bot._keyboard(42, dict(ORDER, author=author), [], admin=True).inline_keyboard[-1]
    assert [(b.text, b.callback_data) for b in last] == \
        [("📨 Отписал", "pitch:42:1"), ("🚫 Блок", "ban:42:1")], "next to «Отписал»"
    users_row = bot._keyboard(42, dict(ORDER, author=author), []).inline_keyboard[-1]
    assert [b.text for b in users_row] == ["📨 Отписал"], "a user never sees «Блок»"
    at = int(datetime(2026, 10, 1, 14, 32, tzinfo=config.tz()).timestamp())
    ban = {"by": 7, "by_name": "Admin <A>", "at": at}
    lifted = bot._keyboard(42, dict(ORDER, author=author), [], admin=True, ban=ban)
    lifted = lifted.inline_keyboard[-1]
    assert (lifted[-1].text, lifted[-1].callback_data) == ("🔓 Разблокировать", "ban:42:0"), \
        "a blocked author's card offers to lift it"
    for nobody in (ORDER, dict(ORDER, author={"key": "no-platform"}), dict(ORDER, author="@x")):
        assert len(bot._keyboard(42, nobody, [], admin=True).inline_keyboard[-1]) == 1, \
            "nobody to block on an order that does not know its author"

    text = bot.render(dict(ORDER, author=author), [], admin=True, ban=ban)
    assert "🚫 Автор в блоке: заблокировал(а) Admin &lt;A&gt; · 01.10 14:32" in text.split("\n"), \
        "who blocked, escaped, on a line of its own"
    assert "в блоке" not in bot.render(dict(ORDER, author=author), [], admin=True), \
        "nothing without a block"
    assert "в блоке" not in bot.render(dict(ORDER, author=author), [], ban=ban), \
        "and nothing on a user's card"
    reposted = bot.render(ORDER, [f"https://t.me/c/{i}/1" for i in range(200)], admin=True, ban=ban)
    assert len(reposted) <= 4096 and "🚫 Автор в блоке" in reposted, \
        "a long run of reposts costs links before it costs the block"


def test_block_button_blocks_the_author_and_marks_every_card():
    """Routed through the real dispatcher, like «Отписал»: admins only; the
    tapped copy and every admin's copy of the author's cards redrawn, no
    user's; and the same button lifts it."""
    from aiogram import Bot
    from aiogram.exceptions import TelegramBadRequest
    from aiogram.types import CallbackQuery, Chat, Message, Update, User

    feed, key = "reddit:blocktest", "reddit:spambot"
    author = {"key": key, "name": "u/SpamBot"}
    first = store.insert_order("block button one", dict(SHOP_ORDER, source=feed, author=author),
                               ["https://t.me/c/2/19"])
    second = store.insert_order("block button two", dict(OTHER, source=feed, author=author), ["l"])
    nobody = store.insert_order("block button nobody", dict(BOT_ORDER, source=feed), ["l"])
    # The admin's own copies in their DM (7, 180 and 181), and a user's copy
    # (4242), which says nothing of blocks and is never edited for one. The
    # taps come from a copy in a chat of its own (group, 177): whatever copy
    # was tapped is the one brought up to date first.
    group = -1005555555556
    store.record_delivery(first, 7, 0, 180)
    store.record_delivery(first, 4242, 0, 178)
    store.record_delivery(second, 7, 0, 181)
    edits, answers = [], []
    late = {"answer": False}

    class FakeBot(Bot):
        async def edit_message_text(self, text, chat_id=None, message_id=None, **kw):
            edits.append((chat_id, message_id, text, kw["reply_markup"].inline_keyboard[-1]))

        async def __call__(self, method, request_timeout=None):
            if late["answer"]:
                # A tap made while the bot was restarting, answered after.
                raise TelegramBadRequest(method=method, message="Bad Request: query is too old")
            answers.append((method.text, bool(method.show_alert)))  # answerCallbackQuery
            return True

    fake = FakeBot(token=os.environ["BOT_TOKEN"])

    def tap(user_id: int, data: str, message_id: int = 177) -> Update:
        user = User(id=user_id, is_bot=False, first_name=f"Ops{user_id}")
        return Update(update_id=1, callback_query=CallbackQuery(
            id="1", from_user=user, chat_instance="ci", data=data,
            message=Message(message_id=message_id, date=datetime.now(),
                            chat=Chat(id=group, type="supergroup"), from_user=user),
        ))

    async def feed_one(update: Update) -> set[tuple[int, int]]:
        edits.clear()
        await bot.dp.feed_update(fake, update)
        return {(c, m) for c, m, *_ in edits}

    every = {(group, 177), (7, 180), (7, 181)}
    block, lift = f"ban:{first}:1", f"ban:{first}:0"

    async def taps():
        assert await feed_one(tap(5, block)) == set()
        assert "только админы" in answers[-1][0] and answers[-1][1], "a stranger is told why"
        assert store.blocked(key) is None, "and blocks nobody"

        assert await feed_one(tap(7, block)) == every, \
            "every admin's card of the author's still on disk is redrawn, not only this" \
            " order's, and no user's"
        text, alert = answers[-1]
        assert text.startswith("u/SpamBot в блоке") and "Разблокировать" in text and not alert
        assert len(text) <= 200, "within what Telegram takes in an answer"
        assert store.blocked(key)["by"] == 7 and store.blocked(key)["order_id"] == first
        assert all("🚫 Автор в блоке: заблокировал(а) Ops7" in text for *_, text, _ in edits)
        assert {row[-1].callback_data for *_, row in edits} == {f"ban:{first}:0", f"ban:{second}:0"}
        assert (4242, 178) not in {(c, m) for c, m, *_ in edits}
        assert all(row[0].callback_data.startswith("pitch:") for *_, row in edits), \
            "«Отписал» stays where it was"

        assert await feed_one(tap(7, block, message_id=99)) == {(group, 99)}, \
            "a copy drawn before the block is brought up to date, alone"
        assert "уже в блоке" in answers[-1][0]
        assert await feed_one(tap(5, lift)) == set() and store.blocked(key) is not None, \
            "nor can a stranger lift one"
        assert "только админы" in answers[-1][0]

        assert await feed_one(tap(7, lift)) == every
        assert "разблокирован" in answers[-1][0] and store.blocked(key) is None
        assert all("в блоке" not in text and row[-1].text == "🚫 Блок" for *_, text, row in edits)
        assert await feed_one(tap(7, lift)) == {(group, 177)}
        assert "уже не в блоке" in answers[-1][0], "a double tap lifts nothing"

        late["answer"] = True
        try:
            assert await feed_one(tap(7, block)) == every, \
                "an answer Telegram refuses as too old does not cost the redraw"
        finally:
            late["answer"] = False
        assert store.blocked(key) is not None
        assert await feed_one(tap(7, lift)) == every

        await feed_one(tap(7, f"ban:{nobody}:1"))
        assert "неизвестен" in answers[-1][0] and answers[-1][1]
        for data in ("ban:424242424:1", "ban:²:1", f"ban:{first}"):
            await feed_one(tap(7, data))
            assert answers[-1] == (texts.order_gone(bot.ORDER_DAYS, texts.BAN_GONE), True), data
            assert "/block" in answers[-1][0], "and says what still can"
        await fake.session.close()

    real, bot.bot = bot.bot, fake
    try:
        asyncio.run(taps())
    finally:
        bot.bot = real
        store.block(key, None)


def test_blocked_lists_every_block_and_unblock_lifts_one():
    """The one place a block can be found once its card is gone."""
    empty = Msg()
    asyncio.run(bot.cmd_blocked(empty))
    assert "Никто не заблокирован" in empty.replies[0]
    stranger = Msg(user_id=999)
    asyncio.run(bot.cmd_blocked(stranger))
    assert "только для админов" in stranger.replies[0]

    now = store.now()
    # Keys no order has: /unblock redraws the author's cards, and these have none.
    store.block("telegram:4243", {"name": "@CmdSpam", "by": 7, "by_name": "Admin", "at": now})
    store.block("reddit:cmdspam", {"name": "u/CmdSpam", "by": 7, "by_name": "A & B", "at": now})
    store.block("hn:twin", {"name": "twin", "by": 7, "at": now - 60})
    store.block("reddit:twin", {"name": "twin", "by": 7, "at": now - 60})
    try:
        listed = Msg()
        asyncio.run(bot.cmd_blocked(listed))
        text = "\n".join(listed.replies)
        for key in ("telegram:4243", "reddit:cmdspam", "hn:twin", "reddit:twin"):
            assert f"<code>{key}</code>" in text, key
        assert "A &amp; B" in text and "(4)" in text, "escaped, and counted"
        assert text.count("Заблокировал(а) 7") == 1, "who blocked is said once per group"

        def unblock(arg: str) -> str:
            m = Msg()
            asyncio.run(bot.cmd_unblock(m, args(arg)))
            return m.replies[0]

        assert "Использование" in unblock("") and "&lt;" in unblock("")
        assert "не в блоке" in unblock("nobody")
        assert "несколько" in unblock("twin"), "a name two platforms share needs the key"
        assert "Разблокирован" in unblock("hn:twin") and store.blocked("hn:twin") is None
        assert "Разблокирован" in unblock("twin"), "and once it is one, the name does"
        assert "Разблокирован" in unblock("CMDSPAM") and store.blocked("telegram:4243") is None, \
            "by the name, with or without @, whatever its case"
        assert "Разблокирован" in unblock("u/cmdspam") and store.blocked("reddit:cmdspam") is None
        assert store.list_blocked() == []
    finally:
        for key in ("telegram:4243", "reddit:cmdspam", "hn:twin", "reddit:twin"):
            store.block(key, None)


def test_block_command_finds_an_author_with_no_card():
    """/block: the bots that cost the most never get a card to press «Блок»
    on. Only an author the journal saw post, by key, id or handle — never by
    a display name — and a list is blocked whole or not at all."""
    keys = ("telegram:55501", "reddit:cmdtrainer", "mail:make/cmdforum", "mail:n8n/cmdforum",
            "telegram:55502", "telegram:55503", "hn:cmdspambot", "reddit:55598",
            "hn:CmdCase", "hn:cmdcase", "telegram:55505", "hn:cmdjohn", "reddit:cmdsmith",
            "mail:li/cmdacme cmdcorp", "mail:li/cmdacme", "hn:cmdcorp")
    chat = "telegram:-1005550001"
    rows: list[tuple[str, str]] = []

    def wrote(source: str, ext: str, author: str, author_id: str | None, ago: int = 0) -> None:
        ext = f"blockcmd-{ext}"
        rows.append((source, ext))
        pipeline._journal(Post(source=source, external_id=ext, text="спам", url="l",
                               author=author, author_id=author_id), "stage1")
        store.conn().execute("UPDATE journal SET at = at - ? WHERE source = ? AND external_id = ?",
                             (ago, source, ext))

    # A bot that renamed itself: one author, counted whole, under its new name.
    wrote(chat, "old", "@CmdOldName", "55501", ago=600)
    for i in range(3):
        wrote(chat, f"flood{i}", "@CmdFlooder", "55501")
    # A picture with no caption: journalled with the name and no id, which is
    # no key — not one more of the flooder's posts.
    rows.append((chat, "blockcmd-pic"))
    pipeline.skipped(Post(source=chat, external_id="blockcmd-pic", text="", url="l",
                          author="@CmdFlooder"), "no_text")
    wrote("reddit:blockcmd", "t1", "u/CmdTrainer", "cmdtrainer")
    wrote("mail:n8n", "m1", "CmdForum", "n8n/cmdforum")
    wrote("mail:make", "m2", "CmdForum", "make/cmdforum")
    # Display names: «Анна Смирнова» typed is two entries, and a stranger is
    # plain «Анна».
    wrote(chat, "anna1", "Анна Смирнова", "55502")
    wrote(chat, "anna2", "Анна", "55503")
    wrote("hn:blockcmd", "h1", "cmdspambot", "cmdspambot")
    wrote("reddit:blockcmd", "digits", "u/55598", "55598")
    wrote("hn:blockcmd", "case1", "CmdCase", "CmdCase")
    for i in range(3):
        wrote("hn:blockcmd", f"case{i + 2}", "cmdcase", "cmdcase")
    # Every word of a name with a space in it is somebody's handle elsewhere.
    wrote(chat, "john", "Cmdjohn Cmdsmith", "55505")
    wrote("hn:blockcmd", "john", "cmdjohn", "cmdjohn")
    wrote("reddit:blockcmd", "smith", "u/cmdsmith", "cmdsmith")
    wrote("mail:li", "acme1", "Cmdacme Cmdcorp", "li/cmdacme cmdcorp")
    wrote("mail:li", "acme2", "Cmdacme", "li/cmdacme")
    wrote("hn:blockcmd", "corp", "cmdcorp", "cmdcorp")
    store.conn().commit()
    card = store.insert_order(
        "block command card", dict(SHOP_ORDER, source="reddit:blockcmd",
                                   author={"key": "reddit:cmdtrainer", "name": "u/CmdTrainer"}),
        ["l"])
    redrawn = []

    async def redraw_admins(order_id):
        redrawn.append(order_id)

    def block(arg: str | None, user_id: int = 7) -> str:
        m = Msg(user_id=user_id)
        m.from_user.full_name = "Admin & Co"
        asyncio.run(bot.cmd_block(m, args(arg)))
        return "\n".join(m.replies)

    def blocked() -> set[str]:
        return {r["author"] for r in store.list_blocked()}

    saved, bot._redraw_admins = bot._redraw_admins, redraw_admins
    try:
        assert "только для админов" in block("@CmdFlooder", user_id=999)
        assert blocked() == set(), "a stranger blocks nobody"
        assert "Использование" in block("") and "&lt;" in block(None)

        text = block("@cmdflooder")
        assert "@CmdFlooder" in text and "<code>telegram:55501</code>" in text, \
            "by its username, whatever its case: the key is the sender id"
        assert f"постов за {cfg.journal_days} дн.: 4" in text, \
            "every post under either name, and not the picture, which had no key"
        ban = store.blocked("telegram:55501")
        assert (ban["name"], ban["by"], ban["by_name"], ban["order_id"]) == \
            ("@CmdFlooder", 7, "Admin & Co", None), "as the button stores it, with no card"
        assert balanced(text) and "/unblock" in text

        text = block("Анна, Смирнова\nu/CMDTRAINER reddit:u/CmdTrainer")
        assert blocked() == {"telegram:55501"}, "one entry that names nobody, nobody is blocked"
        assert "<code>Анна</code>" in text and "<code>Смирнова</code>" in text \
            and "Никого не заблокировал" in text, "a display name is no handle"
        assert "u/CMDTRAINER → <code>reddit:cmdtrainer</code>" in text, "what it would have blocked"
        assert "reddit:u/CmdTrainer → <code>reddit:cmdtrainer</code>" in text
        assert "Никого не заблокировал" in block("@cmdspambot"), \
            "an @name is a Telegram username, not a namesake on Hacker News"
        assert "Никого не заблокировал" in block("55598"), "a bare number is a Telegram id"
        assert "Никого не заблокировал" in block("999999999"), \
            "and one nobody posted under is no one"
        text = block("cmdforum")
        assert "<code>mail:n8n/cmdforum</code>" in text \
            and "<code>mail:make/cmdforum</code>" in text \
            and "нескольких" in text, "a handle on two forums names both keys"
        assert "нескольких" in block("cmdcase") and blocked() == {"telegram:55501"}
        assert balanced(text)
        text = block("Cmdjohn Cmdsmith")
        assert "<code>Cmdjohn Cmdsmith</code>" in text and "запятыми" in text, \
            "bare words side by side are one name, not cmdjohn on HN and cmdsmith on Reddit"
        assert blocked() == {"telegram:55501"}

        text = block("u/CMDTRAINER, mail:make/cmdforum\nhn:CmdCase u/55598 @CmdFlooder,"
                     " cmdspambot, mail:li/cmdacme cmdcorp")
        assert blocked() == {"telegram:55501", "reddit:cmdtrainer", "mail:make/cmdforum",
                             "hn:CmdCase", "hn:cmdspambot", "reddit:55598",
                             "mail:li/cmdacme cmdcorp"}, \
            "a key picks one forum, a key typed whole the one whose case it has, and a" \
            " LinkedIn key keeps its space"
        assert store.blocked("reddit:cmdtrainer")["name"] == "u/CmdTrainer"
        assert redrawn == [card], \
            "an admin's card of theirs still on disk says so, as the button's would"
        assert "уже в блоке — заблокировал(а) Admin &amp; Co" in text
        assert balanced(text)
        text = block("@CmdFlooder telegram:55501")
        assert text.count("<code>telegram:55501</code>") == 1, "one author, one line"

        def unblock(arg: str) -> str:
            m = Msg()
            asyncio.run(bot.cmd_unblock(m, args(arg)))
            return m.replies[0]

        assert "Разблокирован" in unblock("CmdTrainer") \
            and store.blocked("reddit:cmdtrainer") is None, \
            "/unblock takes back by the id what /block blocked by it"
        assert "Разблокирован" in unblock("@CmdFlooder") and store.blocked("telegram:55501") is None

        saved_days, cfg.journal_days = cfg.journal_days, 0
        try:
            assert "Журнал выключен" in block("@CmdFlooder")
            assert store.blocked("telegram:55501") is None
        finally:
            cfg.journal_days = saved_days
    finally:
        bot._redraw_admins = saved
        for key in keys:
            store.block(key, None)
        store.conn().executemany("DELETE FROM journal WHERE source = ? AND external_id = ?", rows)
        # Out of every later check's way.
        store.conn().execute("UPDATE orders SET norm = 'x' WHERE id = ?", (card,))
        store.conn().commit()
