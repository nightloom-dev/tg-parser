"""What the checks share: posts and orders, fake providers, feeds, mailboxes
and chats, and the patches every check runs under.

Run through test_pipeline.py at the repo root.
"""

import asyncio
import contextlib
import functools
import heapq
import itertools
import json
import os
import random
import re
import sqlite3
import time
from collections import Counter
from datetime import UTC, datetime

import httpx2
import openai
from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import (
    CallbackQuery,
    Chat,
    Message,
    PreCheckoutQuery,
    StarTransactions,
    SuccessfulPayment,
    Update,
    User,
)

from src.tgparser.core import llm, notify, pipeline, store, users
from src.tgparser.core import niches as catalog
from src.tgparser.core.config import cfg
from src.tgparser.core.models import Post
from src.tgparser.delivery import outbox
from src.tgparser.delivery import telegram as bot
from src.tgparser.sources.hn import threads as hn_threads
from src.tgparser.sources.reddit import arctic
from src.tgparser.sources.reddit import store as reddit_store
from src.tgparser.sources.telegram import adapter as reader

# The Telegram reader as the registry builds it, minus the network.
tg = reader.TelegramSource()


def post(source: str, external_id: str, text: str, url: str, author: str | None = None) -> Post:
    """A normalised post, the way an adapter hands one over."""
    return Post(source=source, external_id=external_id, text=text, url=url, author=author)


@contextlib.contextmanager
def other_database(path: str):
    """Point store.connect() at a file on disk for the duration of one test.

    connect() closes whatever it replaces, and what it would replace here is
    the in-memory database every other check shares — so the global
    is unbound first and put back afterwards.
    """
    saved_conn, saved_path = store._db, cfg.db_path
    cfg.db_path = path
    del store._db
    try:
        store.connect()
        yield
    finally:
        store._db.close()
        cfg.db_path, store._db = saved_path, saved_conn


ORDER = {
    "role": "Backend-разработчик",
    "stack": ["Python", "FastAPI", "PostgreSQL"],
    "budget": "1500$",
    "description": "Нужно допилить REST API интернет-магазина и покрыть тестами.",
    "red_flags": ["сроки не названы"],
    "client": "@someclient",
}


OTHER = {"role": "UI/UX дизайнер", "stack": ["Figma"], "description": "Редизайн лендинга клиники."}


# These tests share one in-memory database and the module under test is the one
# that collapses similar orders, so anything that must stay a separate order has
# to actually read like one.
BOT_ORDER = {
    "role": "Разработчик Telegram-ботов",
    "stack": ["aiogram", "ЮKassa"],
    "description": "Бот приёма платежей с админкой и выгрузкой заявок в Google Sheets.",
}
SHOP_ORDER = {
    "role": "Верстальщик",
    "stack": ["HTML", "CSS"],
    "description": "Сверстать пять статических страниц по макету в Figma, адаптив.",
}


REAL = """Нужен телеграм-бот на python с оплатой через юкассу, бюджет 40к, срок 2 недели."""


# --- a provider that is down -------------------------------------------------

def api_error(status: int, body: object = None, headers: dict | None = None) -> openai.APIStatusError:
    """A provider's error, the way the openai SDK raises it."""
    request = httpx2.Request("POST", "https://llm.test/v1/chat/completions")
    response = httpx2.Response(status, request=request, headers=headers or {})
    kind = {400: openai.BadRequestError, 401: openai.AuthenticationError,
            403: openai.PermissionDeniedError, 429: openai.RateLimitError}.get(status)
    kind = kind or (openai.InternalServerError if status >= 500 else openai.APIStatusError)
    return kind(f"Error code: {status} - {body}", response=response, body=body)


def answered(content: object):
    return type("R", (), {"choices": [type("C", (), {
        "message": type("M", (), {"content": content})})]})


def moderated() -> openai.PermissionDeniedError:
    return api_error(403, {"error": {"code": 403, "message": "Input flagged", "metadata": {
        "reasons": ["violence"], "flagged_input": "...", "provider_name": "x"}}})


def paused() -> list[str]:
    return [model for model, _, down in llm.state() if down]


@contextlib.contextmanager
def provider(create, retry_min: float = 0.01, retry_max: float = 0.05):
    """llm.client answering through `create`, the outage state of a fresh
    process, retries in hundredths of a second, and the alerts in a list."""
    class Fake:
        class chat:
            class completions:
                pass

    Fake.chat.completions.create = staticmethod(create)
    alerts: list[str] = []

    async def fake_alert(text):
        alerts.append(text)

    saved = llm.client, cfg.llm_retry_min, cfg.llm_retry_max, notify.alert
    # The event waiting calls wake on belongs to the loop it was made in, and
    # every check runs in a new one: fresh gates on the way in, and none left
    # on the way out.
    llm.client = lambda *_: Fake
    fresh_gates()
    cfg.llm_retry_min, cfg.llm_retry_max, notify.alert = retry_min, retry_max, fake_alert
    try:
        yield alerts
    finally:
        llm.client, cfg.llm_retry_min, cfg.llm_retry_max, notify.alert = saved
        fresh_gates()


def fresh_gates() -> None:
    """Every model's standing forgotten, and the reserve's with it."""
    llm._gates.clear()
    llm._on_reserve.clear()
    llm._reserve.update(told=False, answers=0)
    llm._alarms.clear()
    llm._changes = None


# How many stage-2 reads the pipeline runs at once, as it starts.
PARSE_SLOTS = pipeline._parse_slots._value


@contextlib.contextmanager
def quick_pipeline():
    """pipeline.run() at test speed, and none of its state left behind.

    The pipeline's semaphore and lock are made anew: each check runs its own
    event loop, and one a check before left bound to its loop, held when
    contended, fails every post that waits on it here — which then took
    tries enough to outlast a check's patience now and again."""
    saved = cfg.classify_wait
    cfg.classify_wait = 0.01
    pipeline._parse_slots = asyncio.Semaphore(PARSE_SLOTS)
    pipeline._publish_lock = asyncio.Lock()
    try:
        yield
    finally:
        cfg.classify_wait = saved
        pipeline._arrived = pipeline._wake = None
        pipeline._running.clear()
        pipeline._marks.clear()
        pipeline._parse_slots = asyncio.Semaphore(PARSE_SLOTS)
        pipeline._publish_lock = asyncio.Lock()


def stage_1_answers_all(kw) -> object:
    """Stage 1 saying yes to every message in the batch it was sent."""
    return answered(json.dumps({"ids": list(range(kw["messages"][1]["content"].count("### ")))}))


async def _settle(check, seconds: float = 10.0) -> None:
    for _ in range(int(seconds / 0.01)):
        if check():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("never settled")


async def _restart(worker: asyncio.Task | None = None) -> asyncio.Task:
    """What a stop does to the pipeline: every task of it gone, mid-await.
    Then a fresh start."""
    here = asyncio.current_task()
    tasks = [t for t in asyncio.all_tasks() if t is not here]
    for task in tasks:
        task.cancel()
    for task in tasks:
        with contextlib.suppress(asyncio.CancelledError):
            await task
    return asyncio.create_task(pipeline.run())


def queued(source: str) -> list[sqlite3.Row]:
    return store.conn().execute(
        "SELECT * FROM pending WHERE source = ? ORDER BY id", (source,)
    ).fetchall()


# --- a chain of models ---------------------------------------------------------

def plain_all(reports: list[list]) -> str:
    return "\n\n".join(bot._plain(blocks) for blocks in reports)


# --- reddit ------------------------------------------------------------------

# Two posts as the Arctic Shift archive answers `/api/posts/search`, trimmed to
# what anything reads: one a client wrote, with Reddit's own entities in its
# selftext and a zero-width space where they wanted a blank line, and one that
# Reddit's spam filter is holding for the moderators.
ARCHIVED = [
    {"id": "1abc2de", "subreddit": "forhire", "author": "someclient",
     "title": "[Hiring] Django dev for a 3-week build",
     "selftext": "Need a REST API &amp; a small admin panel.\n\nBudget &lt;2000 USD.\n"
                 "DM me.\n\n&#x200B;",
     "created_utc": 1789806600, "retrieved_on": 1789806614,
     "permalink": "/r/forhire/comments/1abc2de/hiring_django_dev/",
     "url": "https://www.reddit.com/r/forhire/comments/1abc2de/hiring_django_dev/",
     "removed_by_category": None, "link_flair_text": "Hiring", "is_self": True},
    {"id": "zz9top", "subreddit": "slavelabour", "author": "otherclient",
     "title": "[TASK] Telegram bot", "selftext": "[removed]",
     "created_utc": 1789806660, "retrieved_on": 1789806671,
     "permalink": "/r/slavelabour/comments/zz9top/task_telegram_bot/",
     "url": "https://www.reddit.com/r/slavelabour/comments/zz9top/task_telegram_bot/",
     "removed_by_category": "reddit", "link_flair_text": "Task", "is_self": True},
]


def archived(post_id: str, sub: str, created: float, title: str | None = None,
             body: str = "Need it done.", removed: str | None = None, **more) -> dict:
    """One post as the archive keeps it."""
    return {"id": post_id, "subreddit": sub, "author": f"client_{post_id}",
            "title": title if title is not None else f"[Hiring] {post_id}",
            "selftext": "[removed]" if removed else body, "created_utc": int(created),
            "permalink": f"/r/{sub}/comments/{post_id}/x/", "removed_by_category": removed,
            **more}


class FakeArchive:
    """arctic.Archive, minus the archive. `items` is everything it holds, in its
    own spelling, served the way it serves them: one subreddit, written after
    `after`, oldest first, a hundred at most. `fail` maps a subreddit — or
    "newest", "ids" — to the exception to raise instead, or to a list of them,
    raised one per request until it runs out."""

    def __init__(self, items=(), *, frontier=None, fail=None, errors=None):
        self.items = list(items)
        self.frontier = frontier
        self.fail = dict(fail or {})
        self.asked: list[tuple[str, int]] = []
        self.looked_up: list[list[str]] = []
        self.errors = Counter(errors or {})
        self.requests = 0

    def _failing(self, key):
        exc = self.fail.get(key)
        if isinstance(exc, list):
            exc = exc.pop(0) if exc else None
        if exc is not None:
            raise exc

    async def newest(self):
        self.requests += 1
        self._failing("newest")
        return int(time.time()) if self.frontier is None else self.frontier

    async def posts(self, subreddit, after, limit=100):
        self.requests += 1
        self.asked.append((subreddit, after))
        self._failing(subreddit)
        rows = sorted((item for item in self.items
                       if str(item.get("subreddit", "")).lower() == subreddit
                       and item["created_utc"] > after), key=lambda item: item["created_utc"])
        return [arctic.row(item) for item in rows[:limit]]

    async def by_ids(self, ids):
        self.requests += 1
        wanted = list(ids)
        self.looked_up.append(wanted)
        self._failing("ids")
        held = {item["id"]: item for item in self.items}
        return [arctic.row(held[i]) for i in wanted if i in held]

    async def latest(self, subreddit):
        self.requests += 1
        self._failing(subreddit)
        rows = [item for item in self.items if str(item.get("subreddit", "")).lower() == subreddit]
        return arctic.row(max(rows, key=lambda item: item["created_utc"])) if rows else None


@contextlib.contextmanager
def subreddits(*names: str, at: int = 0):
    """The subreddit list for the length of one test, put back afterwards —
    every check shares one database — with no cursors, hidden posts, Atom
    mark or losses still owed to the admins left over from another. `at` is
    when they were added, which is also the floor a post has to be newer than."""
    saved = reddit_store.subreddits()
    conn = store.conn()

    def clear():
        for table in ("reddit_subs", "reddit_cursor", "reddit_held", "reddit_read",
                      "reddit_lost", "reddit_polls", "reddit_seen"):
            conn.execute(f"DELETE FROM {table}")
        conn.commit()

    clear()
    for name in names:
        reddit_store.add(name, at)
    try:
        yield
    finally:
        clear()
        for name, added_at in saved.items():
            reddit_store.add(name, added_at)


def drain() -> list[Post]:
    """Everything the sources queued, taken off the queue as the pipeline would."""
    rows = store.pending(10**6)
    store.done(row["id"] for row in rows)
    return [pipeline._load(row["post"]) for row in rows]


# --- forum mailbox -----------------------------------------------------------

# A Discourse notification as it actually arrives: the post in markdown, then
# the signature block that is identical on every letter.
N8N_BODY = """Hi everyone,

We run a self-hosted n8n on Hetzner behind Caddy and need someone to move the
queue over to Redis and push finished orders into Postgres over a webhook.

Long-term, paid hourly.

---

[Visit Topic](https://community.n8n.io/t/need-help/12345/1) or reply to this email to respond.

To unsubscribe from these emails, [click here](https://community.n8n.io/email/unsubscribe/abc).
"""


def letter(body: str = N8N_BODY, **over) -> bytes:
    """One forum letter. Keyword names are header names with dashes spelled as
    underscores; a None value removes that header entirely. Gmail's verdict on
    the forum's signature is on top, as Gmail prepends it, and names the forum
    the List-Id does unless it is given."""
    headers = {
        "Authentication-Results": "",
        "Date": "Sat, 20 Sep 2026 09:12:00 +0000",
        "From": "n8n Community <noreply@community.n8n.io>",
        "To": "nightloom@example.com",
        "Subject": "[n8n Community] [Jobs] Need help moving the n8n queue to Redis",
        "Message-Id": "<topic/12345/67890@community.n8n.io>",
        "List-Id": "n8n Community | Jobs <jobs.community.n8n.io>",
        "List-Archive": "<https://community.n8n.io/t/need-help/12345>",
        "X-Discourse-Post-Id": "67890",
        "X-Discourse-Post-Number": "1",
        "X-Discourse-Topic-Id": "12345",
        "X-Discourse-Category": "Jobs",
        "X-Discourse-Sender": "acme_ops",
        "Content-Type": 'text/plain; charset="UTF-8"',
    }
    for key, value in over.items():
        name = "-".join(word.capitalize() for word in key.split("_"))
        if value is None:
            headers.pop(name, None)
        else:
            headers[name] = value
    if headers.get("Authentication-Results") == "":
        where = f"{headers.get('List-Id', '')} {headers.get('List-Archive', '')}"
        signer = "community.make.com" if "make.com" in where else "community.n8n.io"
        headers["Authentication-Results"] = (
            f"mx.google.com; dkim=pass header.i=@{signer} header.s=s1 header.b=abc")
    raw = "\r\n".join(f"{k}: {v}" for k, v in headers.items()) + "\r\n\r\n" + body
    return raw.encode()


def collecting(into: list):
    """A sink that keeps what it is handed, for the IMAP half of the mailbox:
    what the pipeline does with a post is the pipeline's tests' business."""
    async def sink(post):
        into.append(post)
        return True
    return sink


# --- the operator's commands -------------------------------------------------

class Msg:
    """The handful of Message attributes the handlers actually touch.

    A real aiogram Message needs a Bot, an update and a chat object; the
    commands read four fields off it and answer, so this is the whole surface.
    """

    def __init__(self, user_id=7, chat_id=7, chat_type="private", thread_id=None, topic=False):
        import types as _types
        self.chat = _types.SimpleNamespace(id=chat_id, type=chat_type, title="Группа")
        self.from_user = _types.SimpleNamespace(id=user_id, full_name=f"User {user_id}",
                                                username=None, is_bot=False,
                                                language_code=None)
        self.message_thread_id = thread_id
        self.is_topic_message = topic
        self.replies: list[str] = []

    async def answer(self, text, **_):
        self.replies.append(text)


_real_answer_rich = bot._answer_rich


async def _rich_into_replies(m, content):
    """A rich answer lands where a plain one does, so the checks read one list.
    Anything that is not a Msg goes the real way."""
    if not isinstance(m, Msg):
        return await _real_answer_rich(m, content)
    assert balanced(content) if isinstance(content, str) else True, content
    m.replies.append(bot._plain(content))


bot._answer_rich = _rich_into_replies


def balanced(markup: str) -> bool:
    """Every tag of a rich HTML message closed, in order: Telegram refuses the
    whole message over one that is not, and the command answers nothing."""
    from html.parser import HTMLParser

    class Check(HTMLParser):
        def __init__(self):
            super().__init__()
            self.open, self.ok = [], True

        def handle_starttag(self, tag, attrs):
            if tag not in {"br", "hr"}:
                self.open.append(tag)

        def handle_endtag(self, tag):
            self.ok = self.ok and bool(self.open) and self.open.pop() == tag

    check = Check()
    check.feed(markup)
    check.close()
    return check.ok and not check.open


def args(text: str):
    """CommandObject as the handlers read it — only `.args` is ever touched."""
    import types as _types
    return _types.SimpleNamespace(args=text)


# --- users -------------------------------------------------------------------

# The language of every Phone's Telegram unless it says its own: none, as
# Telegram tells of most. The walk through every screen in English sets it.
TELEGRAM_IN: str | None = None

# A person takes a second or more over each message and tap; the checks send
# them as fast as the machine goes, which account.pace would hold. Its clock
# here is a person's: a second an update. A check about the pace sets its own.
bot.account.pace.clock = functools.partial(next, itertools.count(1.0))


class Phone:
    """One person's chat with the bot, through the real dispatcher.

    `send` types a message, `tap` presses a button by its label on a screen
    (the last one by default). Every message the bot sends or edits is kept by
    its id, so a screen is read as it stands now, and an old one can still be
    tapped the way a person scrolling up would."""

    def __init__(self, user_id: int, name: str = "Анна", chat_type: str = "private",
                 lang: str | None = None):
        # `lang` is the language their Telegram is in, as it tells the bot:
        # what a new user is first written to in (account.speaks).
        self.who = User(id=user_id, is_bot=False, first_name=name, username=f"u{user_id}",
                        language_code=lang or TELEGRAM_IN)
        self.chat = Chat(id=user_id if chat_type == "private" else -user_id, type=chat_type)
        self.screens: dict[int, tuple[str, object]] = {}
        self.sent: list[str] = []      # every message the bot sent, in order
        self.toasts: list[str] = []    # every answer to a tap
        self.alerts: list[bool] = []   # whether it was a window to close, one each
        self.edits: list[int] = []     # the ids of the messages edited
        self.last = 0                  # the screen a tap lands on by default
        self.fail_edit: str | None = None
        # Telegram Stars: the invoices whose links were made, the bot's
        # answers before Stars are taken — (yes, why not) — the refunds
        # asked for, and the bot's list of Stars as Telegram would give it.
        self.links: list = []
        self.checkouts: list[tuple[bool, str | None]] = []
        self.refunds: list[tuple[int, str]] = []
        self.fail_refund: str | None = None
        self.stars_list: list = []
        self._ids = 100
        phone = self

        class FakeBot(Bot):
            async def __call__(self, method, request_timeout=None):
                kind = type(method).__name__
                if kind == "SendMessage":
                    phone._ids += 1
                    phone.sent.append(method.text)
                    phone.screens[phone._ids] = (method.text, method.reply_markup)
                    phone.last = phone._ids
                    return Message(message_id=phone._ids, date=0, text=method.text,
                                   chat=Chat(id=method.chat_id, type="private"))
                elif kind == "DeleteMessage":
                    phone.screens.pop(method.message_id, None)
                elif kind == "EditMessageText":
                    if phone.fail_edit:
                        raise TelegramBadRequest(method=method, message=phone.fail_edit)
                    phone.edits.append(method.message_id)
                    phone.screens[method.message_id] = (method.text, method.reply_markup)
                    phone.last = method.message_id
                elif kind == "SendRichMessage":
                    # /help and the admins' commands, through the module's
                    # own bot, which _feed points here.
                    rich = method.rich_message
                    phone.sent.append(rich.html if rich.html else bot._plain(rich.blocks))
                elif kind == "AnswerCallbackQuery":
                    phone.toasts.append(method.text or "")
                    phone.alerts.append(bool(method.show_alert))
                elif kind == "CreateInvoiceLink":
                    phone.links.append(method)
                    return f"https://t.me/$invoice{len(phone.links)}"
                elif kind == "AnswerPreCheckoutQuery":
                    phone.checkouts.append((method.ok, method.error_message))
                elif kind == "RefundStarPayment":
                    if phone.fail_refund:
                        raise TelegramBadRequest(method=method, message=phone.fail_refund)
                    phone.refunds.append((method.user_id, method.telegram_payment_charge_id))
                elif kind == "GetStarTransactions":
                    offset, limit = method.offset or 0, method.limit or 100
                    return StarTransactions(transactions=phone.stars_list[offset:offset + limit])
                return True

        self.bot = FakeBot(token=os.environ["BOT_TOKEN"])

    def _feed(self, update: Update) -> None:
        # What a handler sends through the module's bot rather than the one
        # the update came with lands here too, and never on the network.
        with patched(bot, "bot", self.bot):
            asyncio.run(bot.dp.feed_update(self.bot, update))

    def send(self, text: str, entities: list | None = None,
             reply_to: str | None = None) -> list[str]:
        """What the bot answered to it. `entities`: its bold, links and the
        rest, as Telegram hands them over. `reply_to`: the text of the bot's
        message it answers."""
        before = len(self.sent)
        asked = Message(message_id=2, date=0, chat=self.chat, text=reply_to) if reply_to else None
        self._feed(Update(update_id=1, message=Message(
            message_id=1, date=datetime.now(UTC), chat=self.chat, from_user=self.who, text=text,
            entities=entities, reply_to_message=asked)))
        return self.sent[before:]

    def checkout(self, payload: str, amount: int, currency: str = "XTR") -> tuple[bool, str | None]:
        """Telegram asking the bot before it takes `amount` Stars for the
        invoice `payload` names: the bot's answer, (yes, why not)."""
        before = len(self.checkouts)
        self._feed(Update(update_id=1, pre_checkout_query=PreCheckoutQuery(
            id="1", from_user=self.who, currency=currency, total_amount=amount,
            invoice_payload=payload)))
        assert len(self.checkouts) == before + 1, "the question was answered once"
        return self.checkouts[-1]

    def pay(self, payload: str, amount: int, charge: str) -> list[str]:
        """Telegram's message that it took `amount` Stars for the invoice
        `payload` names, as the payment `charge`: what the bot said to it."""
        before = len(self.sent)
        self._feed(Update(update_id=1, message=Message(
            message_id=1, date=datetime.now(UTC), chat=self.chat, from_user=self.who,
            successful_payment=SuccessfulPayment(
                currency="XTR", total_amount=amount, invoice_payload=payload,
                telegram_payment_charge_id=charge, provider_payment_charge_id=""))))
        return self.sent[before:]

    def buttons(self, message_id: int | None = None) -> list:
        _, markup = self.screens[message_id or self.last]
        return [b for row in getattr(markup, "inline_keyboard", None) or [] for b in row]

    def labels(self, message_id: int | None = None) -> list[str]:
        return [b.text for b in self.buttons(message_id)]

    def text(self, message_id: int | None = None) -> str:
        return self.screens[message_id or self.last][0]

    def press(self, data: str, message_id: int | None = None) -> str:
        """A tap with this callback data — a button an older version drew,
        say. The answer it got."""
        before = len(self.toasts)
        self._feed(Update(update_id=1, callback_query=CallbackQuery(
            id="1", from_user=self.who, chat_instance="ci", data=data,
            message=Message(message_id=message_id or self.last, date=datetime.now(UTC),
                            chat=self.chat),
        )))
        assert len(self.toasts) == before + 1, f"the tap on {data} was answered once"
        return self.toasts[-1]

    def tap(self, label: str, message_id: int | None = None) -> str:
        found = [b for b in self.buttons(message_id) if b.text == label]
        assert found, f"no «{label}» on the screen: {self.labels(message_id)}"
        return self.press(found[0].callback_data, message_id)


@contextlib.contextmanager
def nobody(*user_ids: int):
    """These ids are nobody's to begin with, and nobody's again after."""
    forget_users(*user_ids)
    try:
        yield
    finally:
        forget_users(*user_ids)


# The plan of a user set up by hand: every card, at once and with no limit a
# day — what a check about anything but the plans wants. The default plan
# holds cards back (users.PLANS), and the plans' own checks set it.
READER_PLAN = "pro"


def set_up(user_id: int, settings: users.Settings | None = None) -> None:
    store.join(user_id, "Готовый", lang=bot.account.speaks(TELEGRAM_IN))
    store.save_settings(user_id, settings or everything())
    store.set_flag(user_id, "set_up", True)
    store.set_plan(user_id, READER_PLAN)


def everything() -> users.Settings:
    """Settings that want every card: both sections, every niche whole."""
    return users.Settings(sections=["order", "vacancy"],
                          niches={n.key: users.ALL for n in catalog.CATALOG})


# What a post needs for a user who wants everything (`everything`) to be sent
# it: an order in a niche of the catalog. A payload of a tier alone has no
# niche, and goes to nobody.
MATCHED = {"tier": "a", "section": "order", "niches": {"dev": []}}
# A niche of the catalog, and nothing else: what makes an order one a repost
# may be folded into (store._FOLDABLE) — one with none reaches nobody.
NICHED = {"niches": {"dev": []}}


def forget_users(*user_ids: int) -> None:
    """Users gone from the shared database, as if they never pressed /start:
    nothing is owed to them either."""
    store.conn().executemany("DELETE FROM users WHERE user_id = ?", [(u,) for u in user_ids])
    store.conn().executemany("DELETE FROM profiles WHERE user_id = ?", [(u,) for u in user_ids])
    store.conn().executemany("DELETE FROM payments WHERE user_id = ?", [(u,) for u in user_ids])
    store.conn().executemany("DELETE FROM groups WHERE owner = ?", [(u,) for u in user_ids])
    store.conn().executemany("DELETE FROM outbox WHERE chat_id = ?", [(u,) for u in user_ids])
    store.conn().commit()


@contextlib.contextmanager
def card_readers(*user_ids: int):
    """Users who finished setup and get every card, for the length of one
    check; gone afterwards."""
    for user_id in user_ids:
        store.join(user_id, f"Reader {user_id}")
        store.save_settings(user_id, everything())
        store.set_flag(user_id, "set_up", True)
        store.set_plan(user_id, READER_PLAN)
    try:
        yield
    finally:
        forget_users(*user_ids)


# --- the outbox --------------------------------------------------------------

def _clock_start() -> float:
    """Where a fake clock starts: past the real time by more than any plan's
    delay, so a row queued now is due on it at once, whatever today's date.
    Started at a fixed moment instead, every row queued after that moment lay
    in the clock's future, and the sender crept up on it IDLE fake seconds at
    a time: the gate slowed by the day once the calendar passed it (R15-008)."""
    return float(int(time.time()) + max(a.delay for a in users.PLANS.values()) + 86_400)


class FakeClock(outbox.Clock):
    """Time that passes only when the sender waits: a minute of Telegram's
    limits in no time at all, and every moment a send was made at known."""

    def __init__(self, at: float | None = None) -> None:
        self.t = _clock_start() if at is None else at

    def now(self) -> float:
        return self.t

    async def sleep(self, seconds: float) -> None:
        self.t += max(0.0, seconds)
        await asyncio.sleep(0)

    async def wait(self, event: asyncio.Event, timeout: float) -> None:
        # The sends in the air first: each takes a turn of the loop or two.
        for _ in range(10):
            if event.is_set():
                return
            await asyncio.sleep(0)
        self.t += max(0.0, timeout)


class LatencyClock(outbox.Clock):
    """Time that passes only when everything waits on it, as a real clock's
    does but in no time: whatever sleeps wakes in the order it is due, so a
    request that takes a while overlaps the ones sent after it, the way a
    request to Telegram does. `drive` moves it on until a task ends."""

    def __init__(self, at: float | None = None) -> None:
        self.t = _clock_start() if at is None else at
        self.timers: list = []
        self.order = itertools.count()

    def now(self) -> float:
        return self.t

    def _timer(self, seconds: float) -> asyncio.Future:
        due = asyncio.get_running_loop().create_future()
        heapq.heappush(self.timers, (self.t + max(0.0, seconds), next(self.order), due))
        return due

    async def sleep(self, seconds: float) -> None:
        await self._timer(seconds)

    async def wait(self, event: asyncio.Event, timeout: float) -> None:
        if event.is_set():
            return
        timer, woken = self._timer(timeout), asyncio.ensure_future(event.wait())
        try:
            await asyncio.wait({timer, woken}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            timer.cancel()
            woken.cancel()

    async def drive(self, task: asyncio.Task) -> None:
        """Until `task` ends: whenever every task waits, time jumps to the
        next sleeper due and wakes it."""
        idle = 0
        while not task.done():
            for _ in range(20):
                await asyncio.sleep(0)
            while self.timers and self.timers[0][2].done():
                heapq.heappop(self.timers)
            if not self.timers:
                idle += 1
                assert idle < 1000, "everything waits, and on nothing the clock can bring"
                continue
            idle = 0
            at, _, due = heapq.heappop(self.timers)
            self.t = max(self.t, at)
            due.set_result(None)


def flush(post=None, *, clock: FakeClock | None = None, rate: float = 25.0, lost=None) -> list:
    """Everything the outbox owes, sent through the bot's own send with
    Telegram replaced by `post` (async (chat_id, text, markup) -> message id),
    or by one that takes everything, on a fake clock. What that one took:
    [(chat_id, text, markup)]. A loss is told to `lost`, if any; a broadcast
    that drains is reported as the bot reports it (bot._settled)."""
    took = []

    async def anything(chat_id, text, markup):
        took.append((chat_id, text, markup))
        return 100_000 + len(took)

    sender = outbox.Sender(bot._send_row, rate=rate, clock=clock or FakeClock(), lost=lost,
                           settled=bot._settled)
    with patched(bot, "_post", post or anything), patched(bot, "sender", sender):
        asyncio.run(sender.run(until_empty=True))
    return took


# --- subreddits from the bot, and the numbers behind reddit and mail ---------

@contextlib.contextmanager
def patched(owner, name, value):
    saved = getattr(owner, name)
    setattr(owner, name, value)
    try:
        yield
    finally:
        setattr(owner, name, saved)


# --- hacker news -------------------------------------------------------------

# Hits as Algolia's search_by_date returns them, trimmed. The order is a real
# one from June 2026's freelancer thread; the link is copied from a real hiring
# post, visible text cut short with "..." the way HN renders a long URL.

HN_FREELANCER, HN_HIRING = (
    {t.key: t for t in hn_threads.THREADS}[key] for key in ("freelancer", "hiring")
)
HN_STORY = {"id": 48358236, "title": "Ask HN: Freelancer? Seeking freelancer? (June 2026)",
            "author": "jon_north", "created_at": 1780332004, "comments": 32}
HN_ORDER = {
    "_tags": ["comment", "author_fnmnlmusic", "story_48358236"],
    "author": "fnmnlmusic",
    "comment_text": (
        "SEEKING FREELANCER | Remote (US+EU only)<p>Stack: Vue3, Ruby+Sinatra, Postgres,"
        " Railway, Cloudflare<p>We&#x27;ve built a new platform in the electronic music"
        " space and need help with design, UI&#x2F;UX, and infrastructure.<p>Please email"
        " ${this_username}@gmail.com if this sounds like a fit."
    ),
    "created_at_i": 1780341157, "objectID": "48361270",
    "parent_id": 48358236, "story_id": 48358236,
    "story_title": "Ask HN: Freelancer? Seeking freelancer? (June 2026)",
}


# --- the journal -------------------------------------------------------------

def journalled(source: str, external_id: str) -> dict:
    """One post's journal row, its JSON columns read."""
    row = store.journal_row(source, external_id)
    assert row is not None, f"no journal row for {source}/{external_id}"
    out = dict(row)
    for key in ("post", "stage1", "stage2", "dup", "card"):
        if out[key]:
            out[key] = json.loads(out[key])
    return out


def judge(kw) -> object:
    """A provider with opinions, by keyword: stage 1 lets through whatever says
    "нужен", stage 2 sorts the rest. An order's fields are its own words, so
    two orders are never one to dedup, nor to any other check's orders."""
    system, user = kw["messages"][0]["content"], kw["messages"][1]["content"]
    if system == llm.CLASSIFY_PROMPT:
        parts = re.split(r"### (\d+)\n", user)[1:]
        keep = [int(parts[i]) for i in range(0, len(parts), 2) if "нужен" in parts[i + 1]]
        return answered(json.dumps({"ids": keep}))
    text = user.split("CANDIDATE:\n", 1)[1]
    if "SMM" in text:
        return answered(json.dumps({"is_order": True, "reject": "not_niche", "evidence": None,
                                    "title": "SMM", "stack": [], "description": "Вести соцсети."}))
    if "просто" in text or "нужен" not in text:
        return answered('{"is_order": false, "reject": null}')
    if "пустой" in text:
        # Nothing filled in but the niche, which an answer that lets a post
        # through cannot leave out (llm._verdict).
        return answered(json.dumps({"is_order": True, "reject": None, "evidence": None,
                                    "title": "", "stack": [], "description": "", **NICHED}))
    return answered(json.dumps({"is_order": True, "reject": None, "evidence": text[:40],
                                "title": text[:40], "stack": [], "description": text,
                                "red_flags": [], "niches": {"dev": []}}))


def gibberish(seed: int, words: int = 8) -> str:
    """Words nobody else's order shares, for an order dedup must leave alone."""
    rng = random.Random(seed)
    return " ".join("".join(rng.choice("бвгджзклмнпрстфхцчшщ") + rng.choice("аеиоуы")
                            for _ in range(3)) for _ in range(words))


@contextlib.contextmanager
def wired(sent: list):
    """Cards into a list: what a check of the journal needs from the rest of
    the pipeline."""
    async def deliver(order_id, payload, links):
        sent.append(order_id)

    saved = notify.deliver
    notify.deliver = deliver
    try:
        yield
    finally:
        notify.deliver = saved
