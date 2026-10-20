"""Telegram bot: management commands and notification delivery.

The single notification channel. Telegram is where the operators read the
feed, whichever platform an order was found on, so this is an output and
not a source — the core reaches it through core.notify and never imports
aiogram itself.

Delivery fans out to two kinds of destination, rendered identically:
  * group topics registered with /bind (chat_id + message_thread_id)
  * direct chats of users who ran /start

Tier decides which of the two a card reaches: a clean order goes to both, a
doubtful one to private chats only, so the group feed stays readable without
anything being thrown away.

A card carrying a drafted reply gets a button instead of the draft itself: the
text is long, and whoever taps it gets it in their own DM, so a shared feed does
not turn into two messages per order for everyone. The message an order was read
from is pulled the same way, through a button of its own.

«Отписал» is a button that writes: whoever wrote to the client says so,
every copy of the card shows it, and /stats counts it under the order's feed —
the number that says where the orders we actually went for came from.

«Блок» is the other: an admin takes the order's author for a bot, and from then
on nothing that author posts on that platform is read (see pipeline.sink).
"""

import asyncio
import hashlib
import hmac
import html
import json
import logging
import os
import re
import sqlite3
import time
import weakref
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable
from datetime import datetime, timedelta
from typing import NamedTuple

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ButtonStyle, ChatType, ParseMode
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    BotCommand,
    BotCommandScopeAllGroupChats,
    BotCommandScopeAllPrivateChats,
    BotCommandScopeChat,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputRichBlock,
    InputRichBlockDetails,
    InputRichBlockFooter,
    InputRichBlockParagraph,
    InputRichBlockSectionHeading,
    InputRichBlockTable,
    InputRichMessage,
    LinkPreviewOptions,
    Message,
    RichBlockTableCell,
    RichTextBold,
)

from ..core import config, llm, logs, profile, registry, store
from ..core.config import cfg

log = logging.getLogger(__name__)

# The delivery channel's own credentials. They live here rather than in the
# shared configuration so that a deployment reading only Reddit still needs
# exactly one Telegram secret — this one — and none of the reader's.
BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
# Only these user ids may run /add, /remove, /bind, /unbind, /list, /stats.
ADMINS = config.ids("ADMIN_IDS")


def validate() -> None:
    """Fail fast at startup rather than at first use."""
    config.req("BOT_TOKEN")
    if not ADMINS:
        raise SystemExit("ADMIN_IDS is empty: nobody could manage the bot")


bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)
# The bot's own @username, learnt at startup: a card's link to the message it
# was read from is a t.me deep link into this bot. Empty until then — and in
# tests and replays, which never start polling — and a card simply has no link.
BOT_USERNAME = ""
# `/start text_<order id>_<signature>`: what that link sends. Signed, because
# order ids count up from one: unsigned, the text of every order still on disk
# would be a loop away for anyone who finds the bot. Keyed off the bot token,
# so rotating it retires the links on old cards — which only live a week.
# Telegram allows [A-Za-z0-9_-] and 64 characters; this is at most 36.
TEXT_START = "text_"
# Callback data of the «Отписал» button: `pitch:<order id>:<1 to mark, 0 to
# take back>`. What the tapped copy offered, not a toggle: a copy drawn before
# the last change — one /last drew, one an edit missed — must not undo it.
PITCH = "pitch:"
# And of «Блок»: `ban:<order id>:<1 to block its author, 0 to lift it>`, for
# the same reason. The author is read off the order, never off the button.
BAN = "ban:"
# What either of them carries after its prefix.
_INTENT_REF = re.compile(r"([0-9]{1,18}):([01])")
_TEXT_REF = re.compile(r"([0-9]{1,18})_([0-9a-f]{12})")
# Telegram's ceiling on a message, counted in UTF-16 units — the stricter of the
# ways it may be counted, so an emoji-heavy post cannot slip over it. Leaves
# room for the header above the text.
SOURCE_TEXT_UNITS = 3900
# Keeps the username retry alive: the loop holds only a weak reference to a task.
_background: set[asyncio.Task] = set()


async def _no_sources(_: str) -> str:
    return "Управление источниками недоступно: ни один источник его не поддерживает."


# Set by main() to the registry's router, which hands the argument to the
# source it belongs to: @chat to Telegram, r/sub to Reddit.
add_source: Callable[[str], Awaitable[str]] = _no_sources
drop_source: Callable[[str], Awaitable[str]] = _no_sources
# {source name: lines for /list}, already escaped, contributed by the sources
# themselves — what is worth showing about a feed is the adapter's business,
# not the bot's.
describe_sources: Callable[[], dict[str, list[str]]] = dict
# {source name: the footnotes those lines need}, under that platform's list.
sources_legend: Callable[[], dict[str, list[str]]] = dict
# {Post.source: readable name}, filled in from the registry.
source_titles: Callable[[], dict[str, str]] = dict
# The last letters for /mail, from whichever source keeps a journal of what it
# read. Only the mailbox does; a platform without one leaves this empty.
recent_letters: Callable[[int], list[str]] = lambda _: []
# {source name: lines about the platform itself}, printed under its line in
# /status. Escaped HTML, written by the sources.
source_vitals: Callable[[], dict[str, list[str]]] = dict


def is_admin(m: Message) -> bool:
    return bool(m.from_user and m.from_user.id in ADMINS)


async def _admin_only(m: Message) -> bool:
    """Say no out loud. A bare `return` made the command look non-existent, and
    a new operator has no way to tell "not for you" from "typo"."""
    if is_admin(m):
        return True
    await m.answer("Эта команда только для админов. /help — что доступно всем.")
    return False


# --- rendering ---------------------------------------------------------------

# Why stage 2 refused to call something an order. Shown on a tier-B card when
# the reason is outside DROP_REASONS, and in /stats for every reason.
REJECT_LABELS = {
    "not_dev": "не разработка",
    "vacancy": "вакансия в штат, не заказ",
    "ad": "реклама",
    "self_promo": "самопиар или резюме",
    "digest": "дайджест из нескольких вакансий",
    "no_task": "нет задачи, только обещание денег",
    # Not stage 2's: the pipeline's, for a staff vacancy whose post is only a
    # title, a company and a place (pipeline.TITLE_ONLY).
    "title_only": "вакансия без описания: только должность и компания",
    # What the mailbox's header filter stops before a model sees the letter. In
    # the same rej:* buckets as stage 2's reasons — that is what makes "why so
    # few cards from a busy forum" a question /stats answers, not the log.
    "reply": "ответ в уже известной теме",
    "not_a_post": "дайджест или служебное письмо",
    "ours": "наш собственный пост",
    "no_topic": "письмо без id темы",
    "unpaid": "вопрос без упоминания оплаты",
    "li_unsigned": "LinkedIn без подписи DKIM",
    "li_template": "незнакомое письмо LinkedIn",
    "li_empty": "алерт LinkedIn без вакансий",
    "li_block": "вакансия LinkedIn, не прочитанная из письма",
}


# Stage 3's verdict, first thing on the card: it is what decides whether the
# rest is worth reading.
SCORE_MARKS = {5: "🟢", 4: "🟢", 3: "🟡", 2: "🟠", 1: "🔴"}
# At or under this a card is a couple of lines and arrives without a sound:
# still there to check the model against, not worth a buzz on arrival.
QUIET_SCORE = 2
# Past this many the stack line says how many more: the card is for deciding,
# the whole list is in the text.
STACK_SHOWN = 5
# The description is cut before it goes into its <blockquote>: _clip cutting
# through one leaves the tag open, and then Telegram takes nothing at all. The
# whole message is a tap away, under «Текст».
DESC_UNITS = 1000
# Tier b with no reject reason: stage 2 found nothing to quote as the task.
NO_QUOTE = "в тексте не нашлось конкретной задачи"
# Under the description of a card whose post is only a title, a company and a
# place: that description is those lines (pipeline._publish), and the task is
# in the posting behind «🔗 Пост», not in the letter.
TITLE_ONLY_NOTE = "📭 <i>В письме больше ничего нет: описание задачи — по кнопке «Пост»</i>"


def _title(payload: dict) -> str:
    """What the order is. `role` is what stage 2 wrote before it named the task.

    Capped: it opens the card inside a <b>, and a title long enough for _clip to
    cut would leave that tag open — Telegram then takes nothing at all."""
    return str(payload.get("title") or payload.get("role") or "Заказ")[:200]


def _quiet(payload: dict) -> bool:
    n = (payload.get("score") or {}).get("n")
    return isinstance(n, int) and n <= QUIET_SCORE


def _head(payload: dict) -> str:
    """The score and what the order is: the line a notification shows."""
    title = html.escape(_title(payload))
    if payload.get("tier") == "v":
        # Why it came to a private chat and not the vacancies' topic.
        market = f"{html.escape(str(m))} · " if (m := payload.get("market")) else ""
        if payload.get("unjudged"):
            market += "без проверки · "
        return f"💼 <b>Вакансия · {market}{title}</b>"
    if score := payload.get("score"):
        n = score.get("n")
        # ⏳ next to the score it qualifies: at the end of a long title it
        # wrapped onto a line of its own.
        stale = " ⏳" if score.get("stale") else ""
        return f"{SCORE_MARKS.get(n, '⚪')} <b>{html.escape(str(n))}/5{stale} · {title}</b>"
    if payload.get("tier", "a") in cfg.score_tiers:
        # Scored tiers always lead with a verdict; without one this card would
        # read like it came from some other bot.
        return f"⚪ <b>без оценки · {title}</b>"
    return f"<b>{title}</b>"


def _why(score: dict) -> list[str]:
    """Stage 3's reasons, a line each: what matched, then what did not — on
    one line the two lists ran together on a phone. `summary` is what it
    wrote before fit and gaps."""
    e = lambda v: html.escape(str(v))  # noqa: E731
    lines = []
    if fit := score.get("fit"):
        lines.append("✅ " + e(", ".join(map(str, fit))))
    # What the facts held it back for first: the reason it is not a 5.
    if gaps := list(dict.fromkeys([*score.get("held", ()), *score.get("gaps", ())])):
        lines.append("❌ " + e(", ".join(map(str, gaps))))
    if not lines and (summary := score.get("summary")):
        lines.append(f"<i>{e(summary)}</i>")
    return lines


def _footer(payload: dict) -> str:
    """Who, where, when."""
    parts = []
    if client := payload.get("client"):
        parts.append(f"👤 {html.escape(str(client))}")
    if where := source_titles().get(payload.get("source") or ""):
        parts.append(html.escape(where))
    if at := _moment(payload.get("posted_at")):
        parts.append(f"🕐 {at}")
    return " · ".join(parts)


def _moment(at: object) -> str:
    """dd.mm HH:MM, or nothing.

    A moment rather than "40 min ago": the card is read, edited and redrawn
    long after it was sent, and a moment stays true. Guarded: a feed that hands
    over milliseconds must cost the time, not the card."""
    if not (isinstance(at, int | float) and at > 0):
        return ""
    try:
        return f"{datetime.fromtimestamp(at, config.tz()):%d.%m %H:%M}"
    except (ValueError, OverflowError, OSError):
        return ""


def _pitched(mark: dict | None) -> str:
    """Who wrote to the client, and when: what tells the rest of the team to
    leave this one be. Escaped HTML, empty with no mark."""
    if not mark:
        return ""
    line = f"📨 Отписано: {html.escape(str(mark.get('name') or 'кто-то'))}"
    return line + (f" · {at}" if (at := _moment(mark.get("at"))) else "")


def _author(payload: dict) -> tuple[str, str] | None:
    """(key, name) of whoever wrote the post the order was read from — what
    «Блок» blocks. None for an order from before the payload named one, or
    from a platform that cannot tell its authors apart."""
    author = payload.get("author")
    if not isinstance(author, dict) or ":" not in str(author.get("key") or ""):
        return None
    return str(author["key"]), str(author.get("name") or author["key"])


def _ban(payload: dict) -> dict | None:
    """The block on the order's author, if there is one."""
    author = _author(payload)
    return store.blocked(author[0]) if author else None


def _banned(ban: dict | None) -> str:
    """Who blocked the author, and when: what tells the team this card is a
    bot's. Escaped HTML, empty with no block."""
    if not ban:
        return ""
    line = f"🚫 Автор в блоке: заблокировал(а) {html.escape(str(ban.get('by_name') or 'админ'))}"
    return line + (f" · {at}" if (at := _moment(ban.get("at"))) else "")


def _text_sig(order_id: int) -> str:
    key = BOT_TOKEN.encode()
    return hmac.new(key, f"{TEXT_START}{order_id}".encode(), hashlib.sha256).hexdigest()[:12]


def text_ref(order_id: int) -> str:
    """The /start argument that fetches this order's text, signed."""
    return f"{TEXT_START}{order_id}_{_text_sig(order_id)}"


def _text_url(order_id: int | None) -> str:
    """Link to the message this order was read from, sent by the bot in DM.

    The post link on the card goes to the chat, which is no help once the
    client has deleted the post or when the reader is not a member there."""
    if not (BOT_USERNAME and order_id):
        return ""
    return f"https://t.me/{BOT_USERNAME}?start={text_ref(order_id)}"


def render(
    payload: dict, links: list[str], mark: dict | None = None, ban: dict | None = None,
) -> str:
    """The card. The post, its text and the draft are buttons: _keyboard.
    `mark` is store.pitched(): whoever wrote to the client, under the footer;
    `ban` is store.blocked() of its author, under that."""
    e = lambda v: html.escape(str(v))  # noqa: E731
    head = [_head(payload)]
    if payload.get("tier") == "b":
        reason = REJECT_LABELS.get(payload.get("reject"), NO_QUOTE)
        head.append(f"🤔 <i>Спорное: {e(reason)}</i>")
    if hidden := payload.get("hidden"):
        # Only /last draws such a card: it never went to any chat.
        head.append(f"🙈 <i>Не доставлено: {e(hidden)}</i>")
    score = payload.get("score") or {}
    why = _why(score)
    # A low score is a card to glance at, not to read: why, and who.
    body, quote = list(why), []
    if not _quiet(payload):
        facts = [f"💰 {e(payload.get('budget') or 'не указан')}"]
        if stack := payload.get("stack"):
            more = f" +{len(stack) - STACK_SHOWN}" if len(stack) > STACK_SHOWN else ""
            facts.append(f"🧩 {e(', '.join(map(str, stack[:STACK_SHOWN])))}{more}")
        body = [" · ".join(facts), *why]
        if cases := score.get("cases"):
            label = "Похожий кейс" if len(cases) == 1 else "Похожие кейсы"
            body.append(f"📁 {label}: {e('; '.join(cases))}")
        if flags := payload.get("red_flags"):
            body.append("⚠️ " + e(" · ".join(map(str, flags))))
        if desc := payload.get("description"):
            quote = [f"<blockquote expandable>{e(_cut_units(str(desc), DESC_UNITS))}</blockquote>"]
        if payload.get("title_only"):
            quote.append(TITLE_ONLY_NOTE)
    # The marks before the links: _clip drops lines from the end, and a card
    # with a long run of reposts must lose links before it loses who wrote.
    foot = [_footer(payload), _pitched(mark), _banned(ban)]
    if len(links) > 1:
        joined = " · ".join(f'<a href="{e(u)}">{i + 1}</a>' for i, u in enumerate(links))
        foot.append(f"🔁 Найдено в {len(links)} чатах: {joined}")
    # A blank line between the blocks, carried by the block's first line rather
    # than a line of its own: _clip drops whole lines, and a gap must go with them.
    lines: list[str] = []
    for block in (head, body, quote, foot):
        if block := [line for line in block if line]:
            lines += [("\n" if lines else "") + block[0], *block[1:]]
    return _clip(lines)


def _clip(lines: list[str]) -> str:
    """Telegram rejects anything over 4096 characters — and anything cut through
    a tag or an entity.

    A blind slice is what a line carrying <code> or &amp; cannot survive: the
    send comes back "can't parse entities" and the command answers nothing at
    all, which is worse than the truncation it was meant to avoid. Whole lines
    go first, because every line assembled here is self-contained HTML. One
    line that is over the limit on its own is cut, then walked back to before
    the tag or entity the cut landed in the middle of.
    """
    text = "\n".join(lines)
    while len(text) > 4096 and len(lines) > 1:
        lines = lines[:-1]
        text = "\n".join(lines) + "\n…"
    if len(text) <= 4096:
        return text
    text = text[:4090]
    opened = max(text.rfind("<"), text.rfind("&"))
    if opened > max(text.rfind(">"), text.rfind(";")):
        text = text[:opened]
    return text + "…"


def _short(link: str) -> str:
    """`nim:nvidia/nemotron-3-ultra` as `nemotron-3-ultra · nim`: what a phone
    line has room for. The whole link stays in /llm's list of failures, where
    it is copied into MODEL_*."""
    provider, _, model = link.partition(":")
    name = model.rsplit("/", 1)[-1]
    # A name too short to stand alone — `openrouter/free` — keeps its path:
    # "free" on its own reads as a state, not a model.
    return f"{name if len(name) > 4 else model} · {provider}" if model else link


def _ul(items: Iterable[str], tag: str = "ul") -> str:
    """Escaped HTML items as a rich message's list, or nothing for none.

    A list item that wraps keeps its indent; a `·`-joined line of plain text
    wrapped to the left edge, under the line it belonged to."""
    items = list(items)
    return f"<{tag}>" + "".join(f"<li>{item}</li>" for item in items) + f"</{tag}>" if items else ""


# Where a rich message's blocks end: a line of text in the fallback.
_RICH_BREAK = re.compile(r"<br\s*/?>|<hr\s*/?>|</(?:p|h\d|li|tr|summary|footer|blockquote|pre|"
                         r"table|ul|ol|details)>", re.IGNORECASE)


def _flat(markup: str) -> str:
    """Rich HTML as plain lines, for when the server will not take it.

    Rich HTML treats a newline as a space — its structure is in the tags — so
    the lines are recovered from those, and every tag goes."""
    text = re.sub(r"<h\d[^>]*>", "\n", markup)  # a heading stands apart
    text = _RICH_BREAK.sub("\n", text)
    text = re.sub(r"<li[^>]*>", "• ", text)
    text = re.sub(r"</t[dh]>(?=\s*<t[dh])", " · ", text)  # between cells only
    text = html.unescape(re.sub(r"<[^>]+>", "", text))
    return re.sub(r"\n{3,}", "\n\n", "\n".join(line.strip() for line in text.split("\n"))).strip()


def _pages(lines: list[str]) -> list[str]:
    """Whole lines, packed into as few messages as Telegram's limit allows.

    For a list that has to arrive whole: _clip drops the tail, which for /list
    with fifty subreddits was the chats, the topics and the hint underneath.
    """
    pages: list[list[str]] = [[]]
    size = 0
    for line in lines:
        line = _clip([line])  # one line over the limit on its own is still cut
        if pages[-1] and size + 1 + len(line) > 4096:
            pages.append([])
            size = 0
        size += len(line) + (1 if pages[-1] else 0)
        pages[-1].append(line)
    return ["\n".join(page).strip("\n") or "…" for page in pages if page]


def _keyboard(
    order_id: int, payload: dict, links: list[str], mark: dict | None = None,
    ban: dict | None = None,
) -> InlineKeyboardMarkup | None:
    """The post, its text and the draft: what a card is opened for, as buttons —
    a thumb finds a button where it misses a link inside a line of text. Under
    them, on a row of their own, «Отписал» and «Блок»: the ones pressed after,
    «Блок» only when the order knows its author.

    The draft's callback data is just the order id: the text itself lives in the
    payload and outlives a restart. Telegram refuses a whole message over one
    button URL it does not like, so only a web link becomes one."""
    row = []
    if links and links[0].startswith(("https://", "http://")):
        row.append(InlineKeyboardButton(text="🔗 Пост", url=links[0]))
    if url := _text_url(order_id):
        row.append(InlineKeyboardButton(text="📄 Текст", url=url))
    if payload.get("reply"):
        row.append(InlineKeyboardButton(text="✍️ Черновик", callback_data=f"reply:{order_id}"))
    rows = [row] if row else []
    if order_id:
        # Green once somebody wrote: the one thing a teammate scrolling the
        # feed has to see before writing to the same client.
        after = [InlineKeyboardButton(
            text="✅ Отписано" if mark else "📨 Отписал",
            callback_data=f"{PITCH}{order_id}:{0 if mark else 1}",
            style=ButtonStyle.SUCCESS if mark else None,
        )]
        if _author(payload):
            after.append(InlineKeyboardButton(
                text="🔓 Разблокировать" if ban else "🚫 Блок",
                callback_data=f"{BAN}{order_id}:{0 if ban else 1}",
            ))
        rows.append(after)
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


def render_draft(payload: dict) -> str:
    """The draft as a code block: Telegram gives those a one-tap copy."""
    return (
        f"✍️ <b>Черновик ответа</b> — {html.escape(_title(payload))}\n"
        f"<i>Сгенерирован по шаблону, перечитай перед отправкой.</i>\n\n"
        f"<pre>{html.escape(str(payload.get('reply') or ''))}</pre>"
    )


def _cut_units(text: str, limit: int) -> str:
    """At most `limit` UTF-16 units of `text`, with an ellipsis when cut."""
    units = 0
    for i, ch in enumerate(text):
        units += 2 if ord(ch) > 0xFFFF else 1
        if units > limit - 1:
            return text[:i] + "…"
    return text


def render_source(arg: str) -> str:
    """The message an order was read from, whole, for the card's text link.

    `arg` is what came after /start, from anyone at all: nothing is looked up
    until its signature checks out."""
    ref = _TEXT_REF.fullmatch(arg.removeprefix(TEXT_START))
    if ref is None or not hmac.compare_digest(ref[2], _text_sig(int(ref[1]))):
        return "Ссылка не подходит — открой её с карточки заказа."
    row = store.get_order(int(ref[1]))
    if row is None:
        return f"Заказ не найден — в базе они живут {ORDER_DAYS} дн."
    if not row["text"]:
        return ("Исходный текст этого заказа не сохранён: он пришёл раньше, "
                "чем бот начал их хранить.")
    payload, links = json.loads(row["payload"]), json.loads(row["links"])
    head = f"📄 <b>{html.escape(_title(payload)[:100])}</b> · исходный текст"
    if links:
        head += f' · <a href="{html.escape(links[0])}">источник</a>'
    # One element on purpose: _clip drops whole lines first, and the text is the
    # line that must survive. Cut to fit before escaping, so the cut never
    # lands inside an entity; _clip stays as the backstop.
    body = html.escape(_cut_units(row["text"], SOURCE_TEXT_UNITS))
    return _clip([f"{head}\n\n{body}"])


# Header first, then the columns that answer "is this source worth keeping".
STATS_COLUMNS = (
    ("Источник", None),
    ("Прочитано", "seen"),
    ("Прошло", "passed"),
    ("Заказы", "orders"),
    ("Спорные", "maybe"),
    ("Отписали", "pitched"),
)
# Rows in one platform's table: every subreddit reddit allows (300), so the
# one that never produced an order is on the page to be dropped. Past that
# the footer says how many were left out. 300 rows are ~12.5k characters, well
# inside a rich message's 32768.
STATS_ROWS = 300
# Every counter the pipeline keeps, in the order a message goes through it.
# The table above shows five of them; a single-feed card shows the lot, which
# is the only place `cheap`, `smart`, `replies`, `dupes` and `dropped` were
# ever visible per source rather than summed into the "Итого" line.
COUNTER_LABELS = (
    # Only the mailbox has these: every letter of a forum's, before its header
    # filter. `seen` is then what got past it.
    ("letters", "писем"),
    # LinkedIn's: the job blocks in its letters, before a role in six cities
    # is folded into one post.
    ("jobs", "вакансий в письмах"),
    ("seen", "прочитано"),
    ("cheap", "в фильтр"),
    ("passed", "прошло фильтр"),
    ("smart", "разобрано"),
    ("orders", "заказов"),
    ("maybe", "спорных"),
    # Staff vacancies in IT, to their own topics: offered a contractor instead.
    ("vacancies", "вакансий"),
    # Of the three above, the ones stored and sent nowhere: an order under
    # SCORE_MIN, a vacancy that is not remote, ours and open to us.
    ("hidden", "скрыто фильтром"),
    # Cards stage 2 filled in no title, stack or description for, made of the
    # post's own text instead (pipeline._from_text). Each is counted where its
    # card went too, or as a duplicate; a number that grows says the prompt
    # stopped filling those fields.
    ("empty", "пустых разборов"),
    ("replies", "черновиков"),
    # Orders somebody pressed «Отписал» on, filed on the day the order came:
    # how many of this range's orders were worth writing to, not only found.
    ("pitched", "отписали"),
    ("dupes", "дублей"),
    # Posts whose author somebody blocked with «Блок»: never read.
    ("blocked", "от заблокированных"),
    ("dropped", "мимо"),
    # Sent to stage 2 and no verdict came back: refused, or no JSON in any
    # answer. Not "мимо" — nobody knows whether it was an order.
    ("unparsed", "не разобрано"),
    # Parsed, claimed, and then never delivered. Its own bucket because it is
    # the opposite problem to everything above it: those were not orders, this
    # one was, and it was lost on the way out.
    ("failed", "не доставлено"),
)
# The report's own "Итого": the platform tables below it have the filter's
# columns, so the totals skip the steps only some platforms take.
OVERVIEW_LABELS = tuple(kv for kv in COUNTER_LABELS
                        if kv[0] not in {"letters", "jobs", "cheap", "passed"})
# The same funnel, in the words that fit each platform. Every platform goes
# through the models, so every table has the filter spelled out; the mailbox
# has one step in front of them — the letters its headers stopped — so its
# table starts with every letter and "Прочитано" is what reached the models.
PLATFORM_COLUMNS = {
    "telegram": (
        ("Чат", None),
        ("Прочитано", "seen"),
        ("Прошло фильтр", "passed"),
        ("Заказы", "orders"),
        ("Спорные", "maybe"),
        ("Отписали", "pitched"),
        ("Дубли", "dupes"),
    ),
    "reddit": (
        ("Сабреддит", None),
        ("Прочитано", "seen"),
        ("Прошло фильтр", "passed"),
        ("Заказы", "orders"),
        ("Спорные", "maybe"),
        ("Отписали", "pitched"),
        ("Дубли", "dupes"),
    ),
    "hn": (
        ("Тред", None),
        ("Прочитано", "seen"),
        ("Прошло фильтр", "passed"),
        ("Заказы", "orders"),
        ("Спорные", "maybe"),
        ("Отписали", "pitched"),
        ("Дубли", "dupes"),
    ),
    "mail": (
        ("Форум или алерт", None),
        ("Писем", "letters"),
        ("Новых тем и ролей", "seen"),
        ("Прошло фильтр", "passed"),
        ("Заказы", "orders"),
        ("Спорные", "maybe"),
        ("Отписали", "pitched"),
        ("Дубли", "dupes"),
    ),
}
PLATFORM_NAMES = {
    "telegram": "Telegram", "reddit": "Reddit", "hn": "Hacker News", "mail": "Почта",
}
# On the heading of a platform's /list: once, rather than on each of its lines.
PLATFORM_ICONS = {"telegram": "💬", "reddit": "👽", "hn": "🟧", "mail": "📬"}
# The platform's own counters (store.bump_platform), in the order they happen.
# `err:<kind>` rows are spelled out separately, from ERROR_LABELS.
OPS_LABELS = {
    "reddit": (
        ("poll", "опросов"),
        ("poll_fail", "неудачных"),
        ("pages", "страниц"),
        ("fetched", "записей получено"),
        ("fresh", "новых"),
        ("late", "найдено глубже прошлого опроса"),
        # The narrow feed of job subreddits: its hourly passes, the ones that
        # stopped short, and the posts it found that the merged listing missed.
        ("jobs_pass", "проходов узкой ленты"),
        ("jobs_fail", "неудачных проходов узкой ленты"),
        ("jobs_late", "найдено узкой лентой"),
        ("stale", "старых пропущено"),
        ("gap", "разрывов, посты потеряны"),
        # Kept for the days before paging: a listing that turned over faster
        # than it was read, and lost what fell off its end.
        ("short", "выдача короче интервала"),
    ),
    "hn": (
        ("poll", "опросов"),
        ("poll_fail", "неудачных"),
        ("fetched", "комментариев получено"),
        ("fresh", "новых"),
        ("no_thread", "тред за месяц не найден"),
    ),
    "mail": (
        ("cycle", "циклов"),
        ("cycle_fail", "неудачных"),
        ("letters", "писем"),
        ("foreign", "не с форумов"),
        ("li_off", "LinkedIn, чтение выключено"),
    ),
}
ERROR_LABELS = {
    "429": "429", "5xx": "5xx", "antibot": "анти-бот", "timeout": "таймаут",
    "net": "сеть", "notfeed": "не лента", "redirect": "редирект", "fatal": "отказ",
    "error": "прочее", "imap": "IMAP", "other": "не почтовые", "notjson": "не JSON",
}
# How far back orders themselves survive (store.prune_seen), which is not how
# far back the counters go. Anything derived from `orders` — the top stack —
# under-reports past this, and a long report has to say so out loud.
ORDER_DAYS = max(7, cfg.dedup_window // 86400)


def _platform(source: str) -> str:
    return source.split(":", 1)[0]


def _cell(text: str, first: bool = False, header: bool = False) -> RichBlockTableCell:
    return RichBlockTableCell(
        align="left" if first else "right", valign="middle", text=text, is_header=header or None
    )


def _table(columns: tuple, rows: list[tuple[str, dict]]) -> InputRichBlockTable:
    """A header row, then one row per (name, counters)."""
    cells = [[_cell(name, first=i == 0, header=True) for i, (name, _) in enumerate(columns)]]
    for name, counters in rows:
        cells.append(
            [_cell(name, first=True)]
            + [_cell(str(counters.get(kind, 0))) for _, kind in columns[1:]]
        )
    return InputRichBlockTable(cells=cells, is_bordered=True, is_striped=True)


def _counts(title: str, rows: Iterable[tuple[str, object]]) -> InputRichBlockTable | None:
    """(label, number) pairs as a two-column table — what used to be one
    `·`-joined line, which past five or six of them was a paragraph nobody read."""
    rows = list(rows)
    if not rows:
        return None
    # The title across both columns: a "Сколько" over the numbers said nothing.
    head = RichBlockTableCell(align="left", valign="middle", text=title, is_header=True, colspan=2)
    return InputRichBlockTable(
        cells=[[head]] + [[_cell(label, first=True), _cell(str(n))] for label, n in rows],
        is_bordered=True, is_striped=True,
    )


# What became of a post that reached no feed, each its own line under the
# funnel: at the end of one long line they were lost. The score's minimum,
# reposts, blocked authors and the drop gate are by design; no verdict and no
# delivery may be an order lost, and say so.
OFF_FEED = ("hidden", "dupes", "blocked", "dropped")
LOST = ("unparsed", "failed")


def _totals(totals: dict[str, int], labels: tuple) -> list[InputRichBlockParagraph]:
    """The funnel in one line, what stayed out of the feeds in the next, and
    what may have been lost in a third — only the lines that have a number."""
    def line(kinds: Iterable[str] | None) -> str:
        return " · ".join(f"{label} {totals[kind]}" for kind, label in labels
                          if totals.get(kind) and (kind in kinds if kinds else
                                                   kind not in OFF_FEED + LOST))
    out = [InputRichBlockParagraph(
        text=[RichTextBold(text="Итого: "), line(None) or "ни одного сообщения"]
    )]
    for title, kinds in (("Не в ленте: ", OFF_FEED), ("⚠️ Возможно потеряны: ", LOST)):
        if text := line(kinds):
            out.append(InputRichBlockParagraph(text=[RichTextBold(text=title), text]))
    return out


def _models(counters: dict[str, int]) -> InputRichBlockDetails | None:
    """store.llm_stats as a table under a collapsed heading: the daily report
    is read for the orders, and the models are a tap away for whoever pays."""
    rows, summary = llm_usage(counters)
    if not rows:
        return None
    table = _table((("Модель", None), ("Запросы", "n"), ("Токены", "tok")),
                   [(model, {"n": n, "tok": tok}) for model, n, tok in rows])
    return InputRichBlockDetails(summary=[RichTextBold(text="Модели: "), summary], blocks=[table])


def _by_platform(data: dict[str, dict[str, int]]) -> InputRichBlockTable | None:
    """One row per platform, for comparing them at a glance. None with one only:
    it would repeat the "Итого" line word for word."""
    lanes: dict[str, Counter] = {}
    feeds: Counter = Counter()
    for source, counters in data.items():
        lanes.setdefault(_platform(source), Counter()).update(counters)
        feeds[_platform(source)] += 1
    if len(lanes) < 2:
        return None
    columns = (("Платформа", None), ("Фидов", "feeds"), ("Прочитано", "seen"),
               ("Заказы", "orders"), ("Спорные", "maybe"), ("Отписали", "pitched"),
               ("Дубли", "dupes"))
    ranked = sorted(lanes.items(),
                    key=lambda kv: (-kv[1]["pitched"], -kv[1]["orders"], -kv[1]["seen"]))
    return _table(columns, [
        (PLATFORM_NAMES.get(name, name), {**counters, "feeds": feeds[name]})
        for name, counters in ranked
    ])


def render_stats(
    header: str, data: dict[str, dict[str, int]], titles: dict[str, str], payloads: list[dict],
    ops: dict[str, dict[str, int]], note: str = "", models: dict[str, int] | None = None,
) -> list[list]:
    """One report shared by /stats and the daily recap: the totals, then one
    message per platform, each in the columns that fit it. `models` is
    store.llm_stats over the same days: who answered, and what the reserve cost.

    It used to be one table of 25 rows shared round-robin between platforms,
    which at twenty chats and fifty subreddits showed half of neither.
    """
    order = {name: i for i, name in enumerate(cfg.sources)}
    platforms = sorted({_platform(s) for s in data} | set(ops),
                       key=lambda p: (order.get(p, len(order)), p))
    return [_overview(header, data, payloads, note, models or {})] + [
        render_platform_stats(
            p, f"{PLATFORM_NAMES.get(p, p)} · {header}",
            {s: c for s, c in data.items() if _platform(s) == p}, ops.get(p, {}), titles, {},
        )
        for p in platforms
    ]


def _overview(
    header: str, data: dict[str, dict[str, int]], payloads: list[dict], note: str,
    models: dict[str, int],
) -> list:
    """The report's first message: totals, platforms side by side, stack, rejects.

    Blocks carry their own structure, so nothing here is HTML: chat titles go
    over the wire as plain strings and cannot inject markup.
    """
    blocks: list = [InputRichBlockSectionHeading(text=header, size=2)]
    # Before the early return: a day that only drained a backlog read nothing
    # new, and still paid for every model it asked.
    usage = _models(models)
    if not data:
        blocks.append(InputRichBlockParagraph(text="Ни одного сообщения за период."))
        if usage:
            blocks.append(usage)
        return blocks

    totals: Counter = Counter()
    rejects: Counter = Counter()
    for counters in data.values():
        totals.update(counters)
        rejects.update({k: n for k, n in counters.items() if k.startswith("rej:")})
    blocks += _totals(totals, OVERVIEW_LABELS)
    if platforms := _by_platform(data):
        blocks.append(platforms)

    stacks = Counter(
        tech.strip().lower()
        for p in payloads
        for tech in (p.get("stack") or [])
        if isinstance(tech, str) and tech.strip()
    )
    if top := stacks.most_common(5):
        blocks.append(
            InputRichBlockParagraph(
                text=[RichTextBold(text="Стек: "), " · ".join(f"{t} {n}" for t, n in top)]
            )
        )
    if rejected := _counts("Отсеяно", _rejects(dict(rejects))):
        blocks.append(rejected)
    if usage:
        blocks.append(usage)

    blocks.append(
        InputRichBlockFooter(
            text="Заказы уходят в привязанные ветки и в личку, спорные — только в личку, "
            "вакансии — только в ветки для вакансий. "
            "«Отписали» — заказы с нажатой «Отписал», по дню, когда заказ пришёл."
            + (f" {note}" if note else "")
        )
    )
    return blocks


def _tokens(n: int) -> str:
    if n >= 999_500:  # what would round to "1000k"
        return f"{n / 1_000_000:.1f}M"
    return f"{n / 1000:.0f}k" if n >= 1000 else str(n)


def llm_usage(counters: dict[str, int]) -> tuple[list[tuple[str, int, str]], str]:
    """store.llm_stats as (model, answers, tokens) rows, most used first, and
    a total with the share the reserve took — whether the free models are
    actually carrying the load is the question it answers. Plain text."""
    answers = {kind[4:]: n for kind, n in counters.items() if kind.startswith("llm:")}
    if not answers:
        return [], ""
    tokens = {kind[8:]: n for kind, n in counters.items() if kind.startswith("llm-tok:")}
    total = sum(answers.values())
    rows = [
        (_short(model), n, _tokens(tokens[model]) if tokens.get(model) else "—")
        for model, n in sorted(answers.items(), key=lambda kv: (-kv[1], kv[0]))
    ]
    summary = f"всего {total}"
    if reserve := counters.get("llm-reserve", 0):
        # "0 %" read as "the reserve took nothing" while it was paid for.
        share = round(100 * reserve / total)
        summary += f" · резерв {reserve} ({share or '<1'} %)"
    return rows, summary


def _rejects(counters: dict[str, int]) -> list[tuple[str, int]]:
    """The rej:* buckets, spelled out, the biggest first."""
    return [
        (REJECT_LABELS.get(kind[4:], kind[4:]), n)
        for kind, n in sorted(counters.items(), key=lambda kv: -kv[1])
        if kind.startswith("rej:")
    ]


def render_source_stats(
    header: str, data: dict[str, dict[str, int]], titles: dict[str, str],
    daily: dict[str, dict[str, int]], note: str = "",
) -> list:
    """Everything kept about one feed, plus its day-by-day line.

    The wide table has room for five counters and describes the Telegram
    pipeline; this is where a mailbox feed or a subreddit gets to show all of
    its numbers, and where a source that died three days ago stops hiding
    behind the days it was alive.
    """
    blocks: list = [InputRichBlockSectionHeading(text=header, size=2)]
    if not data:
        blocks.append(InputRichBlockParagraph(text="По этому источнику ничего не найдено."))
        return blocks
    for source, counters in sorted(data.items()):
        blocks.append(
            InputRichBlockParagraph(
                text=[RichTextBold(text=f"{titles.get(source) or source} "), f"({source})"]
            )
        )
        # Up to fourteen counters: a table, not a line three screens wide.
        blocks.append(_counts("Счётчики", [(label, counters[kind]) for kind, label in COUNTER_LABELS
                                           if counters.get(kind)])
                      or InputRichBlockParagraph(text="ни одного сообщения"))
        if rejected := _counts("Отсеяно", _rejects(counters)):
            blocks.append(rejected)
    if daily:
        blocks.append(render_days_table(daily))
    if note:
        blocks.append(InputRichBlockFooter(text=note))
    return blocks


def render_days_table(
    daily: dict[str, dict[str, int]], columns: tuple = STATS_COLUMNS
) -> InputRichBlockTable:
    """One row per day, so a source that stopped is visible as a row of zeroes."""
    # dd.mm, as every other date in the bot: the year is the same all week, and
    # "10-02" read as the tenth of February.
    return _table((("День", None),) + columns[1:],
                  [(_day(bucket), daily[bucket]) for bucket in sorted(daily)])


def _day(bucket: str) -> str:
    """A YYYY-MM-DD day as dd.mm."""
    return f"{bucket[8:10]}.{bucket[5:7]}"


def _ops(platform: str, ops: dict[str, int]) -> list[tuple[str, int]]:
    """The platform's own counters: polls, cycles, then errors by kind."""
    return [(label, ops[kind]) for kind, label in OPS_LABELS.get(platform, ())
            if ops.get(kind)] + [
        (f"ошибка: {ERROR_LABELS.get(kind[4:], kind[4:])}", n)
        for kind, n in sorted(ops.items(), key=lambda kv: -kv[1])
        if kind.startswith("err:")
    ]


def render_platform_stats(
    platform: str, header: str, data: dict[str, dict[str, int]], ops: dict[str, int],
    titles: dict[str, str], daily: dict[str, dict[str, int]], note: str = "",
) -> list:
    """/stats reddit, /stats mail: one platform, in columns that fit it.

    The wide table is the Telegram pipeline's; here a subreddit shows what the
    filter let through and a forum how many of its letters were new topics,
    with the platform's own polls, cycles and errors underneath.
    """
    columns = PLATFORM_COLUMNS.get(platform, STATS_COLUMNS)
    blocks: list = [InputRichBlockSectionHeading(text=header, size=2)]
    if not data and not ops:
        blocks.append(InputRichBlockParagraph(text="Ни одного сообщения за период."))
        return blocks
    if data:
        totals: Counter = Counter()
        for counters in data.values():
            totals.update(counters)
        blocks += _totals(totals, COUNTER_LABELS)
        # Feeds whose orders somebody wrote to first, then the ones that
        # produced orders — those are the numbers that decide whether a chat
        # or a subreddit is worth keeping on the list.
        ranked = sorted(data.items(), key=lambda kv: (
            -kv[1].get("pitched", 0), -kv[1].get("orders", 0), -kv[1].get("seen", 0),
        ))
        shown = ranked[:STATS_ROWS]
        blocks.append(_table(columns, [(titles.get(s) or s, c) for s, c in shown]))
        if len(ranked) > len(shown):
            blocks.append(InputRichBlockParagraph(
                text=f"Показаны {len(shown)} из {len(ranked)}."
            ))
    if work := _counts("Работа источника", _ops(platform, ops)):
        blocks.append(work)
    rejects: Counter = Counter()
    for counters in data.values():
        rejects.update({k: n for k, n in counters.items() if k.startswith("rej:")})
    if rejected := _counts("Отсеяно", _rejects(dict(rejects))):
        blocks.append(rejected)
    if daily:
        blocks.append(render_days_table(daily, columns))
    blocks.append(InputRichBlockFooter(
        text=" ".join(filter(None, ("Один источник целиком: /stats <ключ>.", note)))
    ))
    return blocks


def render_days(header: str, daily: dict[str, dict[str, int]], note: str = "") -> list:
    """The whole deployment, day by day. Answers "when did it stop"."""
    blocks: list = [InputRichBlockSectionHeading(text=header, size=2)]
    if not daily:
        blocks.append(InputRichBlockParagraph(text="Ни одного сообщения за период."))
        return blocks
    blocks.append(render_days_table(daily))
    blocks.append(
        InputRichBlockFooter(text=note or "Один источник целиком: /stats <ключ>.")
    )
    return blocks


def _plain(node: object) -> str:
    """Flat text of a block tree. Used for dry-run logs and as the fallback body
    when the server will not take a rich message."""
    if isinstance(node, str):
        return node
    if isinstance(node, InputRichBlockDetails):
        return f"{_plain(node.summary)}\n{_plain(node.blocks)}"
    if isinstance(node, list):
        if node and isinstance(node[0], RichBlockTableCell):
            sep = " · "  # a table row
        else:
            # Blocks and table rows stack, but a paragraph's own pieces are
            # one line of text.
            sep = "\n" if node and isinstance(node[0], (InputRichBlock, list)) else ""
        return sep.join(filter(None, (_plain(n) for n in node)))
    for attr in ("text", "cells", "blocks", "items"):
        if (child := getattr(node, attr, None)) is not None:
            return _plain(child)
    return ""


# --- delivery ----------------------------------------------------------------

def _destinations(tier: str = "a") -> list[tuple[int, int]]:
    """(chat_id, thread_id) pairs. thread_id 0 means no topic.

    Tier B never reaches a bound group: those feeds are read by a whole team, and
    a doubtful card there costs more attention than it saves. Tier V — a staff
    vacancy — goes to the topics bound with /bind vacancies and nowhere else."""
    if tier == "v":
        return [(t["chat_id"], t["thread_id"]) for t in store.list_targets("vacancies")]
    dests = ([(t["chat_id"], t["thread_id"]) for t in store.list_targets("orders")]
             if tier == "a" else [])
    dests += [(uid, 0) for uid in store.list_subscribers()]
    return dests


async def _send(
    chat_id: int, thread_id: int, text: str, markup: InlineKeyboardMarkup | None = None,
    silent: bool = False,
) -> Message | None:
    try:
        return await bot.send_message(
            chat_id, text,
            message_thread_id=thread_id or None,
            link_preview_options=NO_PREVIEW,
            reply_markup=markup,
            disable_notification=silent,
        )
    except TelegramRetryAfter as exc:
        # Bursty by nature, and worth a line each: a feed running ten minutes
        # late looks like a slow source until the log says who is throttling.
        log.warning("throttled by Telegram on %s/%s, waiting %ss",
                    chat_id, thread_id, exc.retry_after)
        await asyncio.sleep(exc.retry_after + 1)
        return await _send(chat_id, thread_id, text, markup, silent)
    except TelegramForbiddenError:
        # Blocked, kicked, or the topic was deleted: stop trying forever.
        log.warning("dropping unreachable destination %s/%s", chat_id, thread_id)
        # Both, then one alert — and only when something was actually dropped.
        # That condition is also what bounds the recursion: alert() sends through
        # this same function, so an admin who blocked the bot would otherwise
        # drop themselves, alert about it, drop themselves again, for ever.
        gone = store.remove_target(chat_id, thread_id)
        gone = store.remove_subscriber(chat_id) or gone
        if gone:
            where = f"{chat_id}/{thread_id}" if thread_id else str(chat_id)
            await alert(
                f"⚠️ <b>Отвалилась доставка</b>\nTelegram отказал в отправке в "
                f"<code>{where}</code>, привязка снята. Бота выгнали из группы, "
                "удалили ветку или заблокировали в личке.\n\n"
                "Вернуть: /bind внутри нужной ветки, /bind vacancies — если это "
                "была ветка вакансий."
            )
    except TelegramBadRequest:
        log.exception("send failed for %s/%s", chat_id, thread_id)
    return None


async def _send_rich(chat_id: int, thread_id: int, content: list | str) -> None:
    """A rich message: `content` is blocks, or rich HTML — what the commands
    whose lines come from the sources use, since those lines are HTML already."""
    rich = (InputRichMessage(html=content) if isinstance(content, str)
            else InputRichMessage(blocks=content))
    try:
        await bot.send_rich_message(chat_id, rich, message_thread_id=thread_id or None)
    except TelegramRetryAfter as exc:
        await asyncio.sleep(exc.retry_after + 1)
        await _send_rich(chat_id, thread_id, content)
    except (TelegramBadRequest, TelegramForbiddenError):
        # Covers a server that does not know sendRichMessage yet, and a message
        # past its limits (32768 characters, 500 blocks): a /blocked that
        # outgrew one. The numbers matter more than the layout, and _send
        # handles a dead destination.
        log.warning("rich send failed for %s/%s, falling back to text", chat_id, thread_id)
        # Escaped: the blocks are plain strings, and the text path is HTML. A
        # footer saying "/stats <ключ>" or a chat called "A & B" otherwise gets
        # "can't parse entities", and the fallback delivers nothing either.
        # Paged, not clipped: three hundred subreddits are well past one message,
        # and the clipped tail was the totals and the lost-posts line.
        flat = _flat(content) if isinstance(content, str) else _plain(content)
        for page in _pages(html.escape(flat).split("\n")):
            await _send(chat_id, thread_id, page)


async def _answer_rich(m: Message, content: list | str) -> None:
    """m.answer, as a rich message: into the topic it was asked in, if any."""
    await _send_rich(m.chat.id, (m.message_thread_id or 0) if m.is_topic_message else 0, content)


async def alert(text: str) -> None:
    """Operational trouble, to the admins only — never to an order feed.

    Delivery failures here are swallowed on purpose: an alert that cannot be
    sent must not take down the caller that was already reporting a problem.
    """
    if cfg.dry_run:
        log.info("[dry-run] alert: %s", text)
        return
    for user_id in ADMINS:
        try:
            await _send(user_id, 0, text)
        except Exception:
            log.exception("alert to %s failed", user_id)


async def deliver(order_id: int, payload: dict, links: list[str]) -> None:
    # A card finished after a restart may have been marked on the copies that
    # did go out: the rest get it marked too.
    mark, ban = store.pitched(order_id), _ban(payload)
    text = render(payload, links, mark, ban)
    tier = payload.get("tier", "a")
    # A vacancy in Russia or Belarus (llm.PRIVATE_MARKETS) goes where tier b
    # goes, private chats only: the team offers it no contractor, and the
    # vacancies' topic is read by all of it. So does a card whose score or
    # check could not be had (`unjudged`, pipeline._complete): the topics get
    # only what passed it, and the card is not lost for that.
    private = (tier == "v" and payload.get("market")) or payload.get("unjudged")
    route = "b" if private else tier
    markup = _keyboard(order_id, payload, links, mark, ban)
    if cfg.dry_run:
        log.info("[dry-run] would send order %s (tier %s):\n%s\n", order_id, tier, text)
        if payload.get("reply"):
            log.info("[dry-run] draft reply for order %s:\n%s\n", order_id, payload["reply"])
        return
    sent = 0
    # A card finished after a restart (pipeline._resume) may already be in some
    # of these: they keep the one they have rather than get a second.
    already = {(r["chat_id"], r["thread_id"]) for r in store.list_deliveries(order_id)}
    for chat_id, thread_id in _destinations(route):
        if (chat_id, thread_id) in already:
            continue
        msg = await _send(chat_id, thread_id, text, markup, _quiet(payload))
        if msg:
            store.record_delivery(order_id, chat_id, thread_id, msg.message_id)
            sent += 1
    if sent and (store.pitched(order_id) != mark or _ban(payload) != ban):
        # Marked, or taken back, on a copy that went out while the rest were
        # still on their way — or its author blocked: those went out as they
        # were, and the redraw the tap made did not know about them yet.
        await refresh(order_id, payload, links)
    if sent:
        log.info("order %s (tier %s) sent to %d destination(s)", order_id, tier, sent)
    elif not already:
        # Everything upstream worked and the card went nowhere. Tier b has no
        # group feed by design, so an operator with no private /start gets
        # silence that looks exactly like "no orders today".
        log.warning(
            "order %s (tier %s) reached no destination — %s", order_id, tier,
            "/bind vacancies in a topic" if route == "v" else
            "/start in private" if route == "b" else "/bind a topic or /start in private",
        )
        if tier == "v" and (route == "v" or payload.get("market")):
            await _vacancies_unbound(private=route == "b")
        elif payload.get("unjudged") and tier != "b":
            # It would have reached a topic had the score answered: a card
            # lost, so counted where losses are, and said to the admins.
            store.bump(str(payload.get("source") or "unknown"), "failed")
            await _unjudged_unbound()


# The day the admins were last told cards have nowhere to go, per kind: the
# vacancies' topic (False), the private chats a vacancy in PRIVATE_MARKETS goes
# to (True), the private chats a card nobody could score goes to ("unjudged").
# In memory: a restart may say it once more that day, which is cheaper than a column.
_unbound_told: dict[bool | str, str] = {}


async def _vacancies_unbound(private: bool = False) -> None:
    """A vacancy card that reached nobody, said to the admins once a day: the
    log alone is nobody's, and every card after this one goes nowhere too."""
    if _unbound_told.get(private) == (today := store.day()):
        return
    _unbound_told[private] = today
    if private:
        await alert(
            "⚠️ <b>Вакансиям РФ и Беларуси некуда идти</b>\nОни уходят только в личку, "
            "а там никто не подписан: карточки сохраняются, но никуда не уходят.\n\n"
            "Напиши боту /start в личке."
        )
        return
    await alert(
        "⚠️ <b>Вакансиям некуда идти</b>\nНи одна ветка не привязана через "
        "/bind vacancies: карточки вакансий сохраняются, но никуда не уходят.\n\n"
        "Привяжи ветку или верни vacancy в DROP_REASONS."
    )


async def _unjudged_unbound() -> None:
    """A card the score or the check could not be had for, that reached
    nobody: said to the admins once a day, like the vacancies above."""
    if _unbound_told.get("unjudged") == (today := store.day()):
        return
    _unbound_told["unjudged"] = today
    await alert(
        "⚠️ <b>Карточкам без оценки некуда идти</b>\nМодель оценки не ответила, и такие "
        "карточки уходят только в личку, а там никто не подписан: они сохраняются, но "
        "никуда не уходят. /stats считает их как «не доставлено».\n\n"
        "Напиши боту /start в личке."
    )


# One redraw of an order's cards at a time. Two at once — a tap and the tap
# that takes it back, a tap and a repost — would each draw what it read before
# the other's edits, and whichever finished last would win on each copy.
_redrawing: weakref.WeakValueDictionary[int, asyncio.Lock] = weakref.WeakValueDictionary()


async def refresh(
    order_id: int, payload: dict, links: list[str], also: Iterable[tuple[int, int]] = (),
    *, sent: bool = True,
) -> None:
    """Rewrite the already-sent cards in place: a repost showed up, or somebody
    pressed «Отписал» or «Блок». `also` is (chat_id, message_id) of copies no delivery
    row knows about — the one /last drew and somebody tapped; with `sent`
    False, those alone.

    Drawn from what the store holds once it is this redraw's turn, so the last
    one always draws the latest links and mark; `payload` and `links` only
    stand in for an order that is gone."""
    lock = _redrawing.setdefault(order_id, asyncio.Lock())
    async with lock:
        mark = None
        if row := store.get_order(order_id):
            payload, links = json.loads(row["payload"]), json.loads(row["links"])
            mark = json.loads(row["pitched"]) if row["pitched"] else None
        ban = _ban(payload)
        text = render(payload, links, mark, ban)
        if cfg.dry_run:
            log.info("[dry-run] would redraw order %s, %d link(s):\n%s\n",
                     order_id, len(links), text)
            return
        markup = _keyboard(order_id, payload, links, mark, ban)
        cards = [(d["chat_id"], d["message_id"]) for d in store.list_deliveries(order_id)
                 ] if sent else []
        for chat_id, message_id in dict.fromkeys(cards + list(also)):
            for _ in range(2):
                try:
                    await bot.edit_message_text(
                        text, chat_id=chat_id, message_id=message_id,
                        link_preview_options=NO_PREVIEW, reply_markup=markup,
                    )
                except TelegramRetryAfter as exc:
                    # Waited out and tried once more: a copy skipped here keeps
                    # a mark that is no longer true. ponytail: edits are
                    # rate-limited harder than sends; if reposts ever get
                    # bursty, batch link updates behind a short debounce instead.
                    await asyncio.sleep(exc.retry_after + 1)
                    continue
                except (TelegramBadRequest, TelegramForbiddenError):
                    log.debug("edit skipped for order %s", order_id)
                break


# --- daily recap -------------------------------------------------------------

async def _sleep_until_recap() -> None:
    now = datetime.now(config.tz())
    target = now.replace(hour=cfg.recap_hour, minute=0, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    # Never zero: waking a hair early would otherwise spin until the second ticks.
    await asyncio.sleep(max(1.0, (target - now).total_seconds()))


async def recap_loop() -> None:
    """Yesterday's numbers, once a morning, to private chats only.

    Bound group topics are order feeds — a daily report there is noise for
    everyone except the one admin who asked for it, so they are skipped.
    """
    while True:
        await _sleep_until_recap()
        try:
            yesterday = store.day(-1)
            # A restart inside the recap hour must not send it twice.
            if not store.claim_recap(yesterday):
                continue
            reports = render_stats(
                f"Итоги за {_day(yesterday)}",
                store.stats_between(yesterday, yesterday),
                source_titles(),
                store.order_payloads(yesterday, yesterday),
                store.platform_stats(yesterday, yesterday),
                models=store.llm_stats(yesterday, yesterday),
            )
            if cfg.dry_run:
                log.info("[dry-run] would send recap:\n%s\n",
                         "\n\n".join(_plain(blocks) for blocks in reports))
                continue
            readers = store.list_subscribers()
            for user_id in readers:
                for blocks in reports:
                    await _send_rich(user_id, 0, blocks)
            # Once a day, so it costs nothing to say — and a recap nobody is
            # subscribed to is otherwise a morning of silence with no cause.
            log.info("recap for %s sent to %d subscriber(s)", yesterday, len(readers))
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("recap failed")


# --- commands ----------------------------------------------------------------

async def _answer(q: CallbackQuery, text: str, alert: bool = False) -> None:
    """Answer a tap that has already changed something. Telegram refuses an
    answer to a query that is too old — a tap made while the bot restarted —
    and that refusal must not cost the redraw of what the tap stored."""
    try:
        await q.answer(text, show_alert=alert)
    except TelegramBadRequest:
        log.info("tap %s answered too late: %s", q.data, text)


@dp.callback_query(F.data.startswith("reply:"))
async def cb_reply(q: CallbackQuery) -> None:
    """The draft goes to whoever asked for it, privately.

    A card in a bound topic is read by the whole team, but only one of them is
    going to write to that client — so the draft is pulled, not pushed.
    """
    order_id = q.data.removeprefix("reply:")
    row = store.get_order(int(order_id)) if order_id.isdigit() else None
    payload = json.loads(row["payload"]) if row else {}
    if not payload.get("reply"):
        await q.answer("Черновик не найден — заказ уже выпал из базы.", show_alert=True)
        return
    try:
        await bot.send_message(
            q.from_user.id, render_draft(payload), link_preview_options=NO_PREVIEW
        )
    except TelegramForbiddenError:
        await q.answer("Сначала напиши мне в личку /start.", show_alert=True)
        return
    except Exception:
        log.exception("draft delivery to %s failed", q.from_user.id)
        await q.answer("Не удалось отправить черновик, посмотри логи.", show_alert=True)
        return
    await q.answer("Черновик в личке.")


@dp.callback_query(F.data.startswith(PITCH))
async def cb_pitch(q: CallbackQuery) -> None:
    """«Отписал»: somebody wrote to this client.

    Marked on every copy of the card, so the rest of the team leaves the client
    be, and counted under the feed the order came from (store.pitch) — which is
    what lets /stats say where the orders we actually went for were found, not
    only where orders were. The button then takes the mark back, because a
    thumb slips; only from whoever set it, or an admin — a mark is somebody's
    word that they wrote, and a teammate tapping a card already taken is told
    whose. A tap on a copy that offers what is already so changes nothing and
    redraws that copy.
    """
    ref = _INTENT_REF.fullmatch(q.data.removeprefix(PITCH))
    row = store.get_order(int(ref[1])) if ref else None
    if row is None:
        await q.answer(f"Заказ не найден — в базе они живут {ORDER_DAYS} дн.", show_alert=True)
        return
    order_id, wanted, who = int(ref[1]), ref[2] == "1", q.from_user
    mark = json.loads(row["pitched"]) if row["pitched"] else None
    # Cut for the alert: Telegram takes 200 characters in a callback answer.
    whose = str((mark or {}).get("name") or "кто-то")[:32]
    if at := _moment((mark or {}).get("at")):
        whose += f", {at}"
    mine = mark is not None and mark.get("by") == who.id
    changed, alert = True, False
    if wanted and mark is None:
        store.pitch(order_id, {"by": who.id, "name": who.full_name[:64], "at": store.now()})
        answer = "Отмечено: клиенту написали. Нажал(а) по ошибке — нажми ещё раз."
    elif not wanted and mark is not None and (mine or who.id in ADMINS):
        store.pitch(order_id, None)
        # An admin taking back a teammate's mark is told whose it was.
        answer, alert = ("Отметка снята.", False) if mine else (f"Снята отметка: {whose}.", True)
    elif mark is None:
        changed, answer = False, "Отметки уже нет — карточка обновлена."
    elif mine:
        changed, answer = False, "Уже отмечено тобой — карточка обновлена."
    else:
        changed, alert = False, True
        answer = (f"Уже отписал(а) {whose}. "
                  "Снять отметку может тот, кто её поставил, или админ.")
    # The answer first: Telegram waits a few seconds for it, and every copy of
    # the card is an edit of its own.
    await _answer(q, answer, alert)
    tapped = [(q.message.chat.id, q.message.message_id)] if q.message else []
    try:
        # Every copy when the mark changed; when it did not, only the tapped one,
        # which may have been out of date.
        await refresh(order_id, json.loads(row["payload"]), json.loads(row["links"]), tapped,
                      sent=changed)
    except Exception:
        # The mark and its count are stored: a card left as it was is the
        # whole cost, and the next refresh or /last draws it right.
        log.exception("order %s: cards could not be redrawn with the mark", order_id)


async def _redraw_author(author: str, first: sqlite3.Row | None = None,
                         tapped: Iterable[tuple[int, int]] = ()) -> None:
    """Every card of `author` still on disk, after a block or its lifting, so
    the whole run of a bot's cards says so — `first`, the order tapped, before
    the rest, with `tapped` copies no delivery row knows about. The block is
    stored by now: a card left as it was is the whole cost of a failure here."""
    try:
        ids = store.orders_by(author)
    except Exception:
        log.exception("the cards of %s could not be found to redraw", author)
        ids = []
    if first is not None:
        ids = [first["id"]] + [i for i in ids if i != first["id"]]
    for order_id in ids:
        try:
            if first is not None and order_id == first["id"]:
                await refresh(order_id, json.loads(first["payload"]), json.loads(first["links"]),
                              tapped)
            else:
                await refresh(order_id, {}, [])
        except Exception:
            log.exception("order %s: cards could not be redrawn with the block", order_id)


@dp.callback_query(F.data.startswith(BAN))
async def cb_ban(q: CallbackQuery) -> None:
    """«Блок»: the author of this order is a bot, or as good as one.

    From then on their posts stop at the door, on every feed of the platform
    (pipeline.sink), and every card of theirs still on disk says who blocked
    them. Admins only: a block quietly costs the whole team whatever that
    author posts next, and anyone at all can /start the bot. The button then
    lifts the block, because a thumb slips; like «Отписал», it carries what it
    offers, so a tap on a copy drawn before the last change changes nothing
    and brings that copy up to date.
    """
    ref = _INTENT_REF.fullmatch(q.data.removeprefix(BAN))
    row = store.get_order(int(ref[1])) if ref else None
    if row is None:
        await q.answer(f"Заказ не найден — в базе они живут {ORDER_DAYS} дн.", show_alert=True)
        return
    order_id, wanted, who = int(ref[1]), ref[2] == "1", q.from_user
    payload = json.loads(row["payload"])
    if (author := _author(payload)) is None:
        await q.answer("Автор этого заказа неизвестен — блокировать некого.", show_alert=True)
        return
    if who.id not in ADMINS:
        await q.answer("Блокировать авторов могут только админы.", show_alert=True)
        return
    key, name = author
    # Cut for the answer: Telegram takes 200 characters in a callback answer.
    shown, ban = name[:48], store.blocked(key)
    if wanted and ban is None:
        changed = store.block(key, {"name": name[:200], "by": who.id,
                                    "by_name": who.full_name[:64], "at": store.now(),
                                    "order_id": order_id})
        answer = (f"{shown} в блоке: посты автора больше не читаются. "
                  "Нажал(а) по ошибке — «Разблокировать».")
    elif not wanted and ban is not None:
        changed = store.block(key, None)
        answer = f"{shown} разблокирован(а): посты снова читаются."
    elif ban is None:
        changed, answer = False, "Автор уже не в блоке — карточка обновлена."
    else:
        changed, answer = False, "Автор уже в блоке — карточка обновлена."
    if changed:
        log.info("%s %s by %s from order %s", "blocked" if wanted else "unblocked",
                 key, who.id, order_id)
    await _answer(q, answer)
    tapped = [(q.message.chat.id, q.message.message_id)] if q.message else []
    if changed:
        await _redraw_author(key, row, tapped)
        return
    try:
        await refresh(order_id, payload, json.loads(row["links"]), tapped, sent=False)
    except Exception:
        log.exception("order %s: the tapped card could not be redrawn", order_id)


PUBLIC_COMMANDS = (
    ("start", "подписаться на заказы"),
    ("stop", "не присылать заказы"),
    ("help", "что умеет бот"),
)
ADMIN_COMMANDS = (
    ("status", "живы ли источники и модели"),
    ("list", "[telegram | reddit | hn | mail] — источники, ветки, подписки"),
    ("stats", "[дней | telegram | reddit | hn | mail | ключ | дни] — что разобрано"),
    ("llm", "[дней] — модели: кто отвечает, кто на паузе, сколько ушло в резерв"),
    ("logs", "[сервис] — последние строки лога"),
    ("mail", "[n] — последние письма с форумов"),
    ("last", "[n] — перерисовать последние заказы"),
    ("add", "@chat | r/sub … — добавить источники, можно списком"),
    ("remove", "@chat | id | r/sub — убрать источник"),
    ("block", "ключ | id | @юзернейм … — заблокировать автора без карточки, можно списком"),
    ("blocked", "заблокированные авторы"),
    ("unblock", "ключ | имя — разблокировать автора"),
    ("bind", "[vacancies] — привязать ветку к заказам или к вакансиям (внутри ветки)"),
    ("unbind", "отвязать ветку"),
)


def help_text(admin: bool) -> str:
    """One text for /start and /help, because two drifted apart immediately.
    Rich HTML: sections under headings, the buttons and commands as lists —
    as eight paragraphs of plain text it was the one message nobody read."""
    out = [
        "<h3>🤖 Что умеет бот</h3>",
        "<p>Бот ищет заказы в подключённых источниках и присылает карточки.</p>",
        "<p>Сюда приходят и чистые заказы, и спорные — те, что не прошли строгий "
        "фильтр, но выбрасывать их рано. В привязанные ветки уходят только чистые, "
        "а вакансии в штат — только в ветки для вакансий.</p>",
    ]
    if cfg.score_tiers:
        marks = [
            "✅ — что совпало, ❌ — что нет",
            "⏳ — похоже, уже неактуален",
            "⚪ — оценить не вышло" + (": такая карточка приходит только в личку"
                                       if cfg.score_min > 1 else ""),
        ]
        if cfg.score_min <= QUIET_SCORE:
            marks.append("заказы на 1–2 приходят короткой карточкой и без звука")
        out += [
            "<h4>Карточка</h4>",
            "<p>Первая строка — оценка от 1 до 5 и суть заказа. Оценка — насколько "
            "заказ подходит команде и актуален ли он ещё."
            + (f" Приходят только заказы на {cfg.score_min}/5"
               + (" и выше" if cfg.score_min < 5 else "")
               + ": остальные бот хранит, но не присылает." if cfg.score_min > 1 else "")
            + "</p>",
            _ul(marks),
        ]
    if cfg.vacancy_check:
        out.append("<p>Вакансии приходят, только если работа удалённая, по нашему стеку "
                   "и открыта для Украины и Чехии.</p>")
    out += [
        "<h4>Кнопки под карточкой</h4>",
        _ul([
            "<b>🔗 Пост</b> — открывает заказ там, где его нашли",
            "<b>📄 Текст</b> — присылает в личку сообщение заказа целиком",
            "<b>✍️ Черновик</b> — готовое первое сообщение клиенту",
            "<b>📨 Отписал</b> — нажми, когда написал(а) клиенту: на всех копиях "
            "карточки появится, кто и когда, а /stats посчитает, сколько заказов и "
            "откуда мы реально пытались взять. Нажал(а) по ошибке — нажми ещё раз",
            "<b>🚫 Блок</b> — автор заказа бот или спамер: его посты больше не "
            "читаются ни в одном чате платформы, а его карточки получат отметку. "
            "Блокируют админы; бота без карточек — /block, снять — «Разблокировать» "
            "на карточке или /unblock",
        ]),
        f"<p>Каждый день в {cfg.recap_hour}:00 подписчикам приходят итоги за прошлые сутки.</p>",
        "<h4>Команды</h4>",
        _ul(map(_usage, PUBLIC_COMMANDS)),
    ]
    if admin:
        out += ["<h4>Админ-команды</h4>", _ul(map(_usage, ADMIN_COMMANDS))]
    return "".join(out)


def _usage(command: tuple[str, str]) -> str:
    """`/list [telegram | reddit] — источники`: the arguments next to the
    command, where they are typed. The menu's text carries them in front of
    the description, after a dash, which in /help read as two descriptions."""
    name, about = command
    args, sep, what = about.partition(" — ")
    return html.escape(f"/{name} {args} — {what}" if sep else f"/{name} — {about}")


async def _learn_username() -> None:
    """For the text link on cards, retried until Telegram answers: a card
    without the link is still a card, but a getMe that failed once at startup
    would otherwise leave every card without it until the next restart."""
    global BOT_USERNAME
    delay = 5.0
    while not BOT_USERNAME:
        try:
            BOT_USERNAME = (await bot.me()).username or ""
        except Exception as exc:
            log.warning("could not learn the bot's username, retrying in %.0fs"
                        " (cards go without a text link until then): %s", delay, exc)
        if not BOT_USERNAME:
            await asyncio.sleep(delay)
            delay = min(delay * 2, 300.0)


@dp.startup()
async def _start_learning_username() -> None:
    # A task, not an await: startup hooks run before polling does, and a getMe
    # that will not answer must not hold the whole bot up.
    task = asyncio.create_task(_learn_username())
    _background.add(task)
    task.add_done_callback(_background.discard)


@dp.startup()
async def _publish_commands() -> None:
    """Fill Telegram's own command menu.

    Without this there is no hint when you type `/` and no menu button, so the
    only way to learn a command was to be told it. Admins get their own list per
    chat scope — a group-wide admin list would advertise them to everyone there.
    """
    public = [BotCommand(command=n, description=d) for n, d in PUBLIC_COMMANDS]
    everything = public + [BotCommand(command=n, description=d) for n, d in ADMIN_COMMANDS]
    try:
        await bot.set_my_commands(public, scope=BotCommandScopeAllPrivateChats())
        await bot.set_my_commands(
            [BotCommand(command="help", description="что умеет бот")],
            scope=BotCommandScopeAllGroupChats(),
        )
    except TelegramAPIError:
        # A menu is not worth failing startup over.
        log.warning("could not publish the command menu", exc_info=True)
    for user_id in ADMINS:
        try:
            await bot.set_my_commands(everything, scope=BotCommandScopeChat(chat_id=user_id))
        except TelegramAPIError:
            # An admin who has never written to the bot has no chat to scope to.
            # One of them must not cost the others their menu.
            log.warning("no command menu for admin %s", user_id)


@dp.message(Command("start"))
async def cmd_start(m: Message, command: CommandObject) -> None:
    if m.chat.type != ChatType.PRIVATE:
        # Used to be silence: the handler was filtered to private chats, so the
        # first thing a new user tried in a group did nothing at all.
        await m.answer("Подписка работает в личке — напиши мне туда /start. /help — справка.")
        return
    if (args := command.args or "").startswith(TEXT_START):
        # A card's text link, not a subscription: whoever taps it in a group
        # feed wants that one message, not every order in their DM from now on.
        await m.answer(render_source(args), link_preview_options=NO_PREVIEW)
        return
    store.add_subscriber(m.chat.id)
    await _answer_rich(m, "<p><b>✅ Подписка на заказы включена.</b></p>" + help_text(is_admin(m)))


@dp.message(Command("help"))
async def cmd_help(m: Message) -> None:
    """Deliberately not private-only: in a group this is the only справка there is."""
    await _answer_rich(m, help_text(is_admin(m)))


@dp.message(Command("stop"), F.chat.type == ChatType.PRIVATE)
async def cmd_stop(m: Message) -> None:
    store.remove_subscriber(m.chat.id)
    # Not "отписан": «Отписал» is the button that says somebody wrote to a client.
    await m.answer("Подписка выключена: заказы сюда больше не приходят. Включить снова — /start.")


# What /bind takes, by feed: the word after it, and what the topic gets.
BIND_FEEDS = {"": ("orders", "заказы"), "orders": ("orders", "заказы"),
              "vacancies": ("vacancies", "вакансии")}


@dp.message(Command("bind"))
async def cmd_bind(m: Message, command: CommandObject) -> None:
    """Run inside the target topic — chat and thread ids are read off the message.
    `/bind vacancies` makes it the vacancies' feed instead of the orders'."""
    if not await _admin_only(m):
        return
    if (feed := BIND_FEEDS.get((command.args or "").strip().lower())) is None:
        await m.answer("Ветка для заказов — /bind, для вакансий — /bind vacancies.")
        return
    kind, what = feed
    if m.chat.type == ChatType.PRIVATE:
        await m.answer("Отправь /bind внутри нужной ветки группы.")
        return
    # is_topic_message guards the forum case: in a plain group message_thread_id
    # is also set on replies, and binding to one would post into nowhere.
    thread_id = m.message_thread_id or 0 if m.is_topic_message else 0
    where = f"ветка {thread_id}" if thread_id else "группа целиком"
    into = f"в ветку {thread_id}" if thread_id else "в эту группу"
    # Prove the bot can post here before promising that it will. "Привязано"
    # used to mean "written down": the first card then failed and _send dropped
    # the binding silently, so the feed simply never started.
    if await _send(m.chat.id, thread_id, f"Проверка связи — сюда пойдут {what}.") is None:
        await m.answer(
            f"Не привязано: не могу писать {into}. Дай боту право отправлять "
            f"сообщения в этой ветке и повтори /bind{' vacancies' if kind == 'vacancies' else ''}."
        )
        return
    title = m.chat.title or str(m.chat.id)
    # A topic carries one feed, so binding it to the other takes it off the
    # first: said out loud, or an orders topic stops getting orders unannounced.
    was = next((t["kind"] for t in store.list_targets()
                if (t["chat_id"], t["thread_id"]) == (m.chat.id, thread_id)), None)
    added = store.add_target(m.chat.id, thread_id, title, kind)
    if added and was is not None:
        gone = next(label for k, label in BIND_FEEDS.values() if k == was)
        await m.answer(f"Перепривязано: {where} — теперь {what}, {gone} сюда больше не придут.")
        return
    await m.answer(f"{'Привязано' if added else 'Уже привязано'}: {where}, {what}.")


@dp.message(Command("unbind"))
async def cmd_unbind(m: Message) -> None:
    if not await _admin_only(m):
        return
    if m.chat.type == ChatType.PRIVATE:
        await m.answer("Отправь /unbind внутри привязанной ветки.")
        return
    removed = store.remove_target(m.chat.id, m.message_thread_id or 0 if m.is_topic_message else 0)
    await m.answer("Отвязано." if removed else "Эта ветка не была привязана.")


# Between two sources of one /add: about the pace of typing them by hand. A
# dozen username lookups or joins within a second is the burst Telegram floods
# and bans for. Reddit spaces its checks further apart on its own.
ADD_GAP = 5.0
# How many times one reference is tried while its source answers "not now"
# (registry.Later), and the pause before the n-th retry is n times the gap.
# Retried right away rather than after the rest of the list: Reddit's throttle
# refused every other check of a pasted list, and the turn right after a
# refusal is the one it answers. A wait Reddit named replaces the pause when it
# is the longer one; Reddit's own spacing is its check's business — it queues
# for its turn (reddit.PROBE_PATIENCE) rather than come back with "not now".
ADD_TRIES = 3
ADD_RETRY_GAP = 30.0
# References per message of a long /add's report. A list of a hundred
# subreddits takes hours, and a deploy in the middle of it would otherwise
# take the whole report with it.
ADD_REPORT_EVERY = 10
# A single /add that has not answered in this many seconds says it is still at
# it: a Reddit check can queue for minutes behind a poll turning its pages.
ADD_NOTE_AFTER = 15.0


async def _say_later(m: Message, delay: float, text: str) -> None:
    await asyncio.sleep(delay)
    try:
        await m.answer(text)
    except Exception:
        log.exception("could not send a note")


async def _add_patiently(ref: str, tries: int, m: Message | None = None) -> str:
    """add_source, asked up to `tries` times while the answer is "not now".

    A Later comes back only when every try was one. `m`, when given, hears
    once that the answer will take a while: a single /add has no other note.
    """
    started = time.monotonic()
    attempt = 1
    reply = await add_source(ref)
    while isinstance(reply, registry.Later) and attempt < tries:
        # A wait the other side named that outlasts every pause still ahead
        # would only come back as the same "not now", without a request.
        wait = reply.wait or 0.0
        if wait > ADD_RETRY_GAP * sum(range(attempt, tries)):
            break
        if m is not None and attempt == 1:
            await m.answer("Пока не вышло — повторю сам, ответ придёт в течение нескольких минут.")
        log.info("/add %s: not now, try %d of %d", ref, attempt, tries)
        await asyncio.sleep(max(ADD_RETRY_GAP * attempt, wait))
        attempt += 1
        reply = await add_source(ref)
    if isinstance(reply, registry.Later) and attempt > 1:
        spent = registry.span(time.monotonic() - started)
        return registry.Later(f"{reply} Попыток: {attempt} за {spent}.")
    return reply


@dp.message(Command("add"))
async def cmd_add(m: Message, command: CommandObject) -> None:
    if not await _admin_only(m):
        return
    # A pasted list is split on spaces, commas and newlines: no reference has
    # them — @names, t.me links, ids and r/subs alike.
    refs = list(dict.fromkeys(r for r in re.split(r"[\s,]+", command.args or "") if r))
    if not refs:
        await m.answer(
            "Использование:\n"
            "/add @channel — Telegram: юзернейм, t.me-ссылка или приватный инвайт t.me/+hash\n"
            "/add r/forhire — сабреддит\n"
            "/add @a @b r/c — несколько сразу: через пробел, запятую или с новой строки\n\n"
            "Почтовые форумы командами не добавляются: как читать их письма, описано "
            "в коде, а ящик — в .env на сервере.\n"
            "Треды Hacker News тоже: они находятся сами каждый месяц, а какие читать — "
            "HN_THREADS в .env."
        )
        return
    if len(refs) == 1:
        note = asyncio.create_task(_say_later(
            m, ADD_NOTE_AFTER,
            "Проверяю — Reddit отвечает не чаще раза в минуту, ответ придёт в течение пары минут.",
        ))
        try:
            reply = await _add_patiently(refs[0], ADD_TRIES, m)
        finally:
            note.cancel()
        await m.answer(reply)
        return
    await m.answer(
        f"Добавляю {len(refs)} по одному, итог — частями по {ADD_REPORT_EVERY}. "
        "Сабреддиты проверяются раз в ~75с, так что их пачка займёт часы. "
        "Что не проверилось сразу (Reddit притормаживает, читатель переподключается), "
        "повторю сам. Если бот перезапустится посреди пачки, пришли её ещё раз: "
        "уже добавленные ответят «уже в списке» без запроса к Reddit."
    )
    lines = []
    # Once a reference used up its tries, whatever is wrong is lasting: the
    # rest get one try each until one goes through, rather than every one of
    # them sitting out the whole schedule for the same "not now".
    # ponytail: batch-wide, not per source — a Reddit ban costs the Telegram
    # refs behind it their retries too; key it by registry.owner if that bites.
    patient = True
    for i, ref in enumerate(refs):
        if i:
            await asyncio.sleep(ADD_GAP)
        try:
            reply = await _add_patiently(ref, ADD_TRIES if patient else 1)
        except Exception as exc:
            # One reference that breaks must not cost the answers for the rest.
            log.exception("/add %s failed", ref)
            reply = f"ошибка: {html.escape(type(exc).__name__)}"
        patient = not isinstance(reply, registry.Later)
        lines += [f"<code>{html.escape(ref)}</code>: {reply}", ""]
        if (i + 1) % ADD_REPORT_EVERY == 0 or i + 1 == len(refs):
            for page in _pages(lines):
                try:
                    await m.answer(page, link_preview_options=NO_PREVIEW)
                except Exception:
                    # The report is for the admin; the references after it have
                    # to be added whether or not this part of it arrived.
                    log.exception("/add: could not send part of the report")
            lines = []


@dp.message(Command("remove"))
async def cmd_remove(m: Message, command: CommandObject) -> None:
    if not await _admin_only(m):
        return
    if not command.args:
        await m.answer("Использование: /remove @channel или r/sub — или id источника из /list")
        return
    await m.answer(await drop_source(command.args.strip()))


# `/stats 7 дни` instead of a flag: the bot is answered from a phone, and a
# word is easier to type than a dash.
STATS_BY_DAY = {"дни", "дням", "по дням", "days"}


@dp.message(Command("stats"))
async def cmd_stats(m: Message, command: CommandObject) -> None:
    if not await _admin_only(m):
        return
    days, needle = 1, ""
    for token in (command.args or "").split():
        if token.isdigit():
            days = max(1, min(90, int(token)))
        else:
            needle = f"{needle} {token}".strip()
    first, last = store.day(-(days - 1)), store.day()
    period = "за сегодня" if days == 1 else f"за {days} дн."
    note = (
        f"Стек считается только по заказам моложе {ORDER_DAYS} дн. — счётчики живут дольше."
        if days > ORDER_DAYS else ""
    )
    titles = source_titles()
    data = store.stats_between(first, last)
    low = needle.lower()

    if low in STATS_BY_DAY:
        reports = [render_days(f"Статистика по дням {period}", store.stats_by_day(first, last), note)]
    elif low in set(cfg.sources) | {_platform(source) for source in data}:
        # A platform by name. `reddit:` with the colon still matches every
        # subreddit's key below, which is the per-feed view it used to be.
        feeds = {source: c for source, c in data.items() if _platform(source) == low}
        reports = [render_platform_stats(
            low, f"{PLATFORM_NAMES.get(low, low)} {period}", feeds,
            store.platform_stats(first, last).get(low, {}), titles,
            store.stats_by_day(first, last, list(feeds)) if days > 1 else {}, note,
        )]
    elif needle:
        # A feed's own key first: `mail:n8n` is a substring of `mail:n8n-questions`.
        picked = {low: data[low]} if low in data else {
            source: counters
            for source, counters in data.items()
            if low in source.lower() or low in (titles.get(source) or "").lower()
        }
        if not picked:
            await m.answer(
                f"Под «{html.escape(needle)}» ничего не нашлось. Подойдёт название или ключ "
                "из /list: @чат, r/имя, mail:n8n."
            )
            return
        reports = [render_source_stats(
            f"«{needle}» {period}", picked, titles,
            store.stats_by_day(first, last, list(picked)) if days > 1 else {}, note,
        )]
    else:
        reports = render_stats(
            f"Статистика {period}", data, titles, store.order_payloads(first, last),
            store.platform_stats(first, last), note, store.llm_stats(first, last),
        )
    for blocks in reports:
        await _send_rich(m.chat.id, m.message_thread_id or 0, blocks)


def _ago(at: float) -> str:
    """How long ago, in the roughest unit that still means something."""
    if not at:
        return "никогда"
    return f"{registry.span(time.time() - at)} назад"


def _uptime(started: float) -> str:
    seconds = int(max(0, time.time() - started))
    hours, minutes = divmod(seconds // 60, 60)
    return f"{hours}ч {minutes}м" if hours else f"{minutes}м"


def _secret(value: str) -> str:
    return "задан" if value else "НЕ ЗАДАН"


def _secrets() -> list[tuple[str, str]]:
    """(variable, value) of every secret the running configuration needs."""
    return [("BOT_TOKEN", BOT_TOKEN)] + [(f"{p.env}_API_KEY", p.api_key) for p in _llm_providers()]


def _missing_keys() -> str:
    """A highlighted line naming every secret that is not set, or nothing."""
    missing = [name for name, value in _secrets() if not value]
    return f"<p><mark>🔑 НЕ ЗАДАН: {html.escape(', '.join(missing))}</mark></p>" if missing else ""


def _html_table(head: tuple[str, ...], rows: Iterable[tuple]) -> str:
    """A rich HTML table, the first column to the left and the numbers to the
    right. The cells are plain values, escaped here."""
    def row(cells: Iterable, tag: str) -> str:
        return "<tr>" + "".join(
            f'<{tag} align="{"left" if i == 0 else "right"}">{html.escape(str(c))}</{tag}>'
            for i, c in enumerate(cells)
        ) + "</tr>"
    return ("<table bordered striped compact>" + row(head, "th")
            + "".join(row(r, "td") for r in rows) + "</table>")


def status_lines() -> list[str]:
    """Everything /status prints, as rich HTML blocks.

    Split out of the handler so the checks can read it without a bot: this is
    the one command whose whole job is to be right about the process it runs in.
    """
    e = html.escape
    out = ["<h3>🩺 Статус</h3>"]
    # Above everything: the two settings that look exactly like "no orders
    # today" from the outside.
    if cfg.dry_run:
        out.append("<p><mark>🧪 DRY_RUN: карточки не отправляются</mark></p>")
    out += [
        _missing_keys(),
        f"<p>⚙️ Процесс: {_uptime(registry.STARTED)} · очередь {store.pending_count()}</p>",
        "<h4>Источники</h4>",
    ]
    vitals = source_vitals()
    for name, state in sorted(registry.health.items()):
        # Judged on what the source itself reported, not on a guessed timeout:
        # nothing here knows that reddit polls every five minutes and the
        # mailbox every minute, and a threshold that does not would call a
        # healthy slow source dead. An error is cleared by the next good cycle,
        # so a red line means "crashed and not back yet".
        mark = "🔴" if state["error"] else ("🟢" if state["last_ok"] else "🟡")
        out.append(f"<p>{mark} <b>{e(name)}</b> · успешный опрос {_ago(state['last_ok'])}</p>")
        details = []
        if state["restarts"]:
            # A source's own uptime only once it differs from the process's.
            details.append(f"↻ перезапусков: {state['restarts']} · "
                           f"в работе {_uptime(state['started_at'])}")
        if state["error"]:
            details.append(f"⚠️ <code>{e(str(state['error'])[:300])}</code>")
        out.append(_ul([*details, *vitals.get(name, [])]))
    if not registry.health:
        out.append("<p>Ни один источник ещё не стартовал.</p>")

    # Per chain, the way the pause is per model: the queue number above next
    # to a paused one is the backlog, not the traffic. The details are /llm's.
    chains, trouble = _chains()
    out += ["<h4>🧠 Модели</h4>", _ul(chains), _ul(trouble), "<p>Подробно — /llm</p>"]
    out.append(f"<p>📤 Привязок: {len(store.list_targets())} · "
               f"подписок: {len(store.list_subscribers())}</p>")
    settings = [
        f"источники: {e(', '.join(cfg.sources))}",
        f"DRY_RUN: {'🧪 ДА — карточки не отправляются' if cfg.dry_run else 'нет'}",
        f"черновики для тиров: {', '.join(sorted(cfg.reply_tiers)) or 'выключено'}",
        f"оценка для тиров: {', '.join(sorted(cfg.score_tiers)) or 'выключено'}"
        + (f" · в ленту от {cfg.score_min}/5 · кейсов в портфолио: {len(profile.cases())}"
           if cfg.score_tiers else ""),
        "проверка вакансий: " + ("удалёнка, наш стек, открыты для нас"
                                 if cfg.vacancy_check else "выключена"),
        # The gate as it runs, which is llm's: an unknown word in DROP_REASONS
        # is ignored there, and showing it here would report a gate that is off.
        f"не доставляются: {e(', '.join(sorted(llm.DROP_REASONS))) or '—'}"
        + (f" · не понял: {e(', '.join(sorted(ignored)))}"
           if (ignored := cfg.drop_reasons - llm.DROP_REASONS) else "")
        # Delivered and bound nowhere: every one is stored, counted and sent to
        # nobody, which otherwise only the log says.
        + (" · ⚠️ вакансиям некуда идти: /bind vacancies в нужной ветке"
           if "vacancy" not in llm.DROP_REASONS and not store.list_targets("vacancies") else ""),
        f"итоги дня в {cfg.recap_hour}:00 ({e(cfg.recap_tz)})",
        # Values, never secrets: this message lands in a chat that outlives it.
        "ключи: " + " · ".join(f"{name} {_secret(value)}" for name, value in _secrets()),
    ]
    # Collapsed: it changes once a month, and was half the message every time.
    out.append(f"<details><summary><b>Конфигурация</b></summary>{_ul(settings)}</details>")
    return [block for block in out if block]


# What each MODEL_* is for, in the words /status and /llm use.
ROLE_TITLES = {
    "MODEL_CHEAP": "stage 1", "MODEL_SMART": "stage 2",
    "MODEL_SCORE": "оценка", "MODEL_REPLY": "черновик",
}
# A model's state at a glance, in the order a chain skips them: gone for good,
# paused, failing, answering.
LLM_MARKS = (("gone", "⛔"), ("paused", "⏸"), ("fails", "🟡"))
LLM_LEGEND = (
    "🟢 отвечает · 🟡 ошибки подряд · ⏸ на паузе, запросы идут к следующей · "
    "⛔ сама не вернётся: поправь ключ или MODEL_*"
)


def _llm_roles() -> list[tuple[list[str], list[str], str]]:
    """(roles, their variables, chain) for every role that runs. Roles on the
    same chain are one entry: the score and the draft default to stage 2's, and
    three identical lines would read as three sets of models."""
    grouped: dict[str, tuple[list[str], list[str]]] = {}
    for var, spec in config.chains():
        roles, names = grouped.setdefault(spec, ([], []))
        roles.append(ROLE_TITLES.get(var, var))
        names.append(var)
    return [(roles, names, spec) for spec, (roles, names) in grouped.items()]


def _llm_providers() -> list[config.Provider]:
    """The providers some running chain uses, in the order they first appear."""
    used = dict.fromkeys(one.provider for _, spec in config.chains() for one in config.links(spec))
    return [cfg.providers[name] for name in used]


def _mark(model: dict) -> str:
    return next((mark for key, mark in LLM_MARKS if model[key]), "🟢")


def _chains() -> tuple[list[str], list[str]]:
    """/status's view of the models, escaped HTML: a line per chain — 🟢 all
    answer, 🟡 some do, 🔴 only the paid reserve or nothing — then every model
    that is not answering, once, though it sits in several chains. The chains
    model by model are /llm's."""
    lines, trouble = [], {}
    for roles, _, spec in _llm_roles():
        chain = llm.chain_state(spec)
        up = [m for m in chain if not (m["gone"] or m["paused"])]
        free = chain[:-1] if len(chain) > 1 else chain
        if len(up) == len(chain) and not any(m["fails"] for m in chain):
            mark, note = "🟢", ""
        elif any(m in up for m in free):
            mark, note = "🟡", ""
        else:
            mark, note = "🔴", " — только резерв, платно" if up else " — ни одна"
        lines.append(f"{mark} {html.escape(', '.join(roles))}: отвечают {len(up)} из {len(chain)}"
                     + note)
        trouble.update({m["link"]: m for m in chain if _mark(m) != "🟢"})
    return lines, [f"{_mark(m)} {html.escape(_short(link))} — {_model_detail(m)[0]}"
                   for link, m in trouble.items()]


def _clock(at: float) -> str:
    moment = datetime.fromtimestamp(at, config.tz())
    today = datetime.now(config.tz()).date()
    return f"{moment:%H:%M}" if moment.date() == today else f"{moment:%d.%m %H:%M}"


def _model_detail(model: dict) -> list[str]:
    """What is wrong with a model, most telling first. Escaped HTML; empty for
    one with nothing to say."""
    parts = []
    if model["gone"]:
        parts.append(html.escape(f"{model['gone']}: {llm.PERMANENT.get(model['gone'], '')}"))
    elif model["paused"]:
        parts.append(f"пауза до {_clock(model['until'])}")
        if model["reset"]:
            parts.append(f"лимит сбросится в {_clock(model['reset'])}")
    if model["fails"]:
        parts.append(f"ошибок подряд: {model['fails']}")
    if model["error"] and not model["gone"]:
        parts.append(html.escape(f"последняя: {model['error']}"))
    return parts


def llm_lines(days: int = 1) -> list[str]:
    """Everything /llm prints, as rich HTML blocks: every chain model by model,
    what is wrong with the ones that are not well — once, though they sit in
    several chains — what was asked of each, and the providers behind them."""
    e = html.escape
    out = ["<h3>🧠 Модели</h3>", _missing_keys()]
    trouble: dict[str, dict] = {}
    for roles, names, spec in _llm_roles():
        chain = llm.chain_state(spec)
        items = []
        for i, model in enumerate(chain, 1):
            tags = ["резерв"] if len(chain) > 1 and i == len(chain) else []
            if not model["json_mode"]:
                tags.append("без JSON-режима")
            items.append(f"{_mark(model)} {e(_short(model['link']))}"
                         + "".join(f" · <i>{tag}</i>" for tag in tags))
            if _model_detail(model):
                trouble.setdefault(model["link"], model)
        out += [f"<h4>{e(', '.join(roles))}</h4>", f"<p><i>{e(' · '.join(names))}</i></p>",
                _ul(items, "ol")]
    if trouble:
        # The whole link here: this is what gets copied into MODEL_*.
        out += ["<h4>⚠️ Паузы и ошибки</h4>", _ul(
            f"{_mark(m)} <code>{e(link)}</code><br>{' · '.join(_model_detail(m))}"
            for link, m in trouble.items()
        )]
    first, last = store.day(-(days - 1)), store.day()
    period = "за сегодня" if days == 1 else f"за {days} дн."
    rows, summary = llm_usage(store.llm_stats(first, last))
    out.append(f"<h4>Запросы {period}</h4>")
    out += ([f"<p>{e(summary)}</p>", _html_table(("Модель", "Запросы", "Токены"), rows)]
            if rows else ["<p>Запросов не было.</p>"])
    out.append("<details><summary><b>Провайдеры</b></summary>" + _ul(
        f"<b>{e(p.name)}</b> · <code>{e(p.shown_url)}</code> · "
        f"{p.env}_API_KEY {_secret(p.api_key)} · таймаут {p.timeout:g} с"
        for p in _llm_providers()
    ) + "</details>")
    out.append(f"<footer>{LLM_LEGEND}</footer>")
    return [block for block in out if block]


@dp.message(Command("status"))
async def cmd_status(m: Message) -> None:
    if not await _admin_only(m):
        return
    await _answer_rich(m, "".join(status_lines()))


@dp.message(Command("llm"))
async def cmd_llm(m: Message, command: CommandObject) -> None:
    if not await _admin_only(m):
        return
    days = next((max(1, min(90, int(t))) for t in (command.args or "").split() if t.isdigit()), 1)
    await _answer_rich(m, "".join(llm_lines(days)))


@dp.message(Command("logs"))
async def cmd_logs(m: Message, command: CommandObject) -> None:
    if not await _admin_only(m):
        return
    service, limit = "", 30
    for token in (command.args or "").split():
        if token.isdigit():
            limit = max(1, min(80, int(token)))
        else:
            service = token
    lines = logs.tail(service, limit)
    if not lines:
        known = ", ".join(logs.services()) or "пока пусто"
        await m.answer(f"Ничего не записано. Сервисы в буфере: {known}.")
        return
    # as_block does its own trimming — the whole tail is one line as far as
    # _clip is concerned — so the count is taken from what survived it.
    block = logs.as_block(lines)
    shown = block.count("\n") + 1
    header = f"📜 <b>{html.escape(service) if service else 'Все сервисы'}</b>, строк: {shown}"
    await m.answer(_clip([header, block]), link_preview_options=NO_PREVIEW)


@dp.message(Command("mail"))
async def cmd_mail(m: Message, command: CommandObject) -> None:
    """The mailbox journal — read from the database, never from IMAP."""
    if not await _admin_only(m):
        return
    limit = 10
    if command.args and command.args.split()[0].isdigit():
        limit = max(1, min(50, int(command.args.split()[0])))
    lines = recent_letters(limit)
    if not lines:
        await m.answer(
            "Журнал писем пуст. Либо почтовый источник не включён (SOURCES в .env), "
            "либо с момента запуска не пришло ни одного письма с отслеживаемых форумов."
        )
        return
    await _answer_rich(m, f"<h3>📬 Последние письма ({len(lines)})</h3>{_ul(lines)}"
                          "<footer>✅ новая тема или алерт LinkedIn, переданы в разбор · ➖ отсеяно"
                          " до моделей, вместо темы — причина</footer>")


@dp.message(Command("last"))
async def cmd_last(m: Message, command: CommandObject) -> None:
    """Redraw the newest cards. The feed scrolls; the orders are still on disk."""
    if not await _admin_only(m):
        return
    limit = 5
    if command.args and command.args.split()[0].isdigit():
        limit = max(1, min(10, int(command.args.split()[0])))
    rows = store.last_orders(limit)
    if not rows:
        await m.answer(f"Заказов нет — в базе они живут {ORDER_DAYS} дн.")
        return
    for row in reversed(rows):  # oldest first, so the newest ends up at the bottom
        payload, links = json.loads(row["payload"]), json.loads(row["links"])
        mark = json.loads(row["pitched"]) if row["pitched"] else None
        ban = _ban(payload)
        await _send(
            m.chat.id, m.message_thread_id or 0,
            render(payload, links, mark, ban), _keyboard(row["id"], payload, links, mark, ban),
        )


# A bare number is a Telegram sender id: the one platform whose authors are
# numbered. A channel posting into a chat as itself has a negative one.
_SENDER_ID = re.compile(r"-?[0-9]{1,20}")
# Authors offered when one name stands for several: past a handful the name
# is no help, and the admin needs the key from somewhere else anyway.
BLOCK_CHOICES = 5


class _Wanted(NamedTuple):
    """One entry of a /block list, as typed."""

    platform: str     # the platform it is limited to, "" for any
    handle: str       # what is left to look for, lowercased as the adapters do
    named: bool       # an `@name`: a Telegram username, and nothing else
    key: str | None   # the whole key, when it was typed as one


def _wanted(ref: str) -> _Wanted:
    """`telegram:123456789`, `@bot`, `u/name`, `reddit:name`, a bare id or
    handle. A prefix says where to look: `@` is a Telegram username, `u/` a
    Reddit account, a bare number a Telegram id, and an `@bot` that has not
    posted lately must not turn up as a namesake on Hacker News."""
    prefix, sep, rest = ref.partition(":")
    platform = prefix.lower() if sep and prefix.lower() in PLATFORM_NAMES else ""
    key = ref if platform else None
    if not platform:
        rest = ref
        if _SENDER_ID.fullmatch(rest):
            platform = "telegram"
    if platform in ("", "reddit") and rest.startswith(("u/", "/u/")):
        platform, rest = "reddit", rest.split("u/", 1)[1]
    return _Wanted(platform, rest.removeprefix("@").lower(), rest.startswith("@"), key)


def _marked(word: str) -> bool:
    """A word of a /block list that says what it is: `@name`, `u/name`, a
    `platform:` key or a Telegram id."""
    prefix, sep, _ = word.partition(":")
    return (word.startswith(("@", "u/", "/u/")) or _SENDER_ID.fullmatch(word) is not None
            or bool(sep) and prefix.lower() in PLATFORM_NAMES)


def _block_refs(args: str) -> list[str]:
    """The entries of a /block list. Commas and newlines part them, and so do
    spaces between words that each say what they are, as in a pasted
    `@a @b telegram:123`. A bare word next to another keeps them together:
    «John Smith» is one name, which matches nobody, rather than `john` on
    Hacker News and `smith` on Reddit; and `mail:li/acme corp` is the
    LinkedIn company it names, not `mail:li/acme` and a `corp` elsewhere."""
    refs = []
    for chunk in re.split(r"[,\n]+", args):
        words = chunk.split()
        if all(map(_marked, words)):
            refs += words
        elif words:
            refs.append(" ".join(words))
    return list(dict.fromkeys(refs))


def _ids_of(key: str) -> set[str]:
    """What an author is typed as by id, lowercased: the id itself, and a
    forum's handle without its `<forum>/`."""
    ident = key.partition(":")[2].lower()
    return {ident, ident.rpartition("/")[2]}


def _is_wanted(author: dict, wanted: _Wanted) -> bool:
    """Whether `author` (store.authors_seen) is who `wanted` names. By id, or
    by a Telegram @username — never by a display name: those are not unique,
    and «Анна Смирнова» typed into a list split on spaces is two entries, the
    first of which would block whoever goes by plain «Анна»."""
    if wanted.platform and not author["key"].startswith(f"{wanted.platform}:"):
        return False
    if any(n and n.lower() == f"@{wanted.handle}" for n in author["names"]):
        return True
    return not wanted.named and wanted.handle in _ids_of(author["key"])


@dp.message(Command("block"))
async def cmd_block(m: Message, command: CommandObject) -> None:
    """«Блок» without a card: the authors who cost the most never get one.

    A bot that floods a chat with thousands of posts a week, every one thrown
    out by stage 1, is a bill and a pile of rejects in /stats with no card to
    press «Блок» on. Same block as the button's (store.block): its posts stop
    at the sink, and any card of theirs still on disk is redrawn with it.

    Only an author the journal saw post is blocked, so a typo blocks nobody
    rather than a stranger, and the answer says how many posts each one left
    there — what tells a spam bot from a person. And all of a list or none of
    it: one entry that names nobody, or several, may be what is left of a
    name that had a space in it, and the rest of it is then no list to trust.
    """
    if not await _admin_only(m):
        return
    refs = _block_refs(command.args or "")
    if not refs:
        await m.answer(
            "Использование: /block &lt;ключ, id или юзернейм&gt; — заблокировать автора без "
            "карточки, если бот видел его посты.\n"
            "/block @spambot — Telegram-юзернейм; u/name — Reddit; ник на HN или форуме\n"
            "/block telegram:123456789 — ключ, как в /blocked; в Telegram можно просто id\n"
            "/block @a @b reddit:c — несколько сразу: через пробел, запятую или с новой строки; "
            "слова без @, u/ или ключа — только через запятую или с новой строки"
        )
        return
    if not cfg.journal_days:
        await m.answer("Журнал выключен (JOURNAL_DAYS=0), а /block ищет авторов в нём. "
                       "Остаётся кнопка «🚫 Блок» на карточке.")
        return
    wanted = {ref: _wanted(ref) for ref in refs}
    handles = {w.handle for w in wanted.values() if w.handle}
    # One look through the journal for the whole list: it is tens of thousands
    # of rows, read on the loop every chat and the pipeline share.
    authors = store.authors_seen([f"@{h}" for h in handles], handles)
    found: dict[str, dict] = {}
    lines = []
    for ref, w in wanted.items():
        shown = f"<code>{html.escape(ref)}</code>"
        hits = [a for a in authors if w.handle and _is_wanted(a, w)]
        # HN's handles keep their case: a key typed whole is that one.
        exact = [a for a in hits if a["key"] == w.key]
        if exact or len(hits) == 1:
            found[ref] = (exact or hits)[0]
        elif hits:
            lines.append(f"{shown}: так зовут нескольких авторов — укажи ключ:")
            lines += [f"• <code>{html.escape(a['key'])}</code> {html.escape(a['name'] or '')}"
                      f" · постов: {a['posts']}" for a in hits[:BLOCK_CHOICES]]
            if len(hits) > BLOCK_CHOICES:
                lines.append(f"• и ещё {len(hits) - BLOCK_CHOICES}")
        else:
            lines.append(f"{shown}: за {cfg.journal_days} дн. постов от такого автора нет. "
                         "По имени ищутся @юзернеймы и ники, не отображаемые имена."
                         + (" Если это несколько авторов — раздели их запятыми."
                            if " " in ref else ""))
    if lines:
        lines += [f"{html.escape(ref)} → <code>{html.escape(a['key'])}</code>"
                  f" · постов: {a['posts']}" for ref, a in found.items()]
        lines.append("\nНикого не заблокировал: поправь список и пришли его заново.")
        for page in _pages(lines):
            await m.answer(page, link_preview_options=NO_PREVIEW)
        return
    who, blocked, done = m.from_user, [], set()
    for ref, a in found.items():
        # Two entries for one author, `@bot telegram:<its id>`: one line.
        if a["key"] in done:
            continue
        done.add(a["key"])
        shown = (f"{html.escape(a['name'])} · " if a["name"] else "") + \
            f"<code>{html.escape(a['key'])}</code>"
        if ban := store.blocked(a["key"]):
            by = html.escape(ban["by_name"] or str(ban["by"]))
            line = f"{shown}: уже в блоке — заблокировал(а) {by}"
            lines.append(line + (f" · {at}" if (at := _moment(ban["at"])) else ""))
            continue
        name = a["name"][:200] if a["name"] else None
        store.block(a["key"], {"name": name, "by": who.id, "by_name": who.full_name[:64],
                               "at": store.now()})
        log.info("blocked %s by %s with /block", a["key"], who.id)
        blocked.append(a["key"])
        lines.append(f"🚫 {shown} — в блоке; постов за {cfg.journal_days} дн.: {a['posts']}.")
    lines.append("\nСнять — /unblock &lt;ключ или имя&gt;, список — /blocked.")
    for page in _pages(lines):
        await m.answer(page, link_preview_options=NO_PREVIEW)
    # After the answer: the block holds already, and a redraw is Telegram's
    # time, a card per edit.
    for key in blocked:
        await _redraw_author(key)


@dp.message(Command("blocked"))
async def cmd_blocked(m: Message) -> None:
    """Everybody blocked — with «Блок» or /block — newest first: the one place
    a block can be found once the card it was pressed on is gone."""
    if not await _admin_only(m):
        return
    rows = store.list_blocked()
    if not rows:
        await m.answer("Никто не заблокирован. Блокируют кнопкой «🚫 Блок» на карточке заказа "
                       "или командой /block.")
        return
    # Grouped by who blocked: with one or two admins that is said once, not
    # on every line. Newest first within a group, the groups as they come.
    groups: dict[str, list] = {}
    for r in rows:
        groups.setdefault(r["by_name"] or str(r["by"]), []).append(r)
    out = [f"<h3>🚫 Заблокированные авторы ({len(rows)})</h3>"]
    for by, blocked in groups.items():
        out.append(f"<h4>Заблокировал(а) {html.escape(by)}</h4>")
        out.append(_ul(
            f"<b>{html.escape(r['name'] or r['author'])}</b>"
            + (f" · {at}" if (at := _moment(r["at"])) else "")
            + f"<br><code>{html.escape(r['author'])}</code>"
            for r in blocked
        ))
    out.append("<footer>Разблокировать: /unblock &lt;ключ или имя&gt; — или кнопкой на карточке. "
               "Тап по ключу копирует его.</footer>")
    # ponytail: one message; past ~200 authors it outgrows a rich message's 500
    # blocks and _send_rich falls back to paged plain text. Split it if that day comes.
    await _answer_rich(m, "".join(out))


def _handle_of(name: str) -> str:
    """A name as people type it: `@Bot`, `bot` and `BOT` are one."""
    return name.strip().lower().lstrip("@")


@dp.message(Command("unblock"))
async def cmd_unblock(m: Message, command: CommandObject) -> None:
    if not await _admin_only(m):
        return
    wanted = (command.args or "").strip()
    if not wanted:
        await m.answer("Использование: /unblock &lt;ключ или имя&gt; — список в /blocked.")
        return
    rows = store.list_blocked()
    # The key, then the name the block was stored under, then the id: what
    # /block finds an author by, so `/unblock CmdTrainer` lifts the u/CmdTrainer
    # that `/block CmdTrainer` blocked.
    hits = [r for r in rows if r["author"] == wanted] or [
        r for r in rows if r["name"] and _handle_of(r["name"]) == _handle_of(wanted)
    ] or [r for r in rows if _handle_of(wanted) in _ids_of(r["author"])]
    if not hits:
        await m.answer(f"«{html.escape(wanted)}» не в блоке. Список — /blocked.")
        return
    if len(hits) > 1:
        await m.answer(f"Под «{html.escape(wanted)}» несколько авторов — "
                       "укажи ключ из /blocked.")
        return
    key = hits[0]["author"]
    store.block(key, None)
    log.info("unblocked %s by %s", key, m.from_user.id if m.from_user else "?")
    await m.answer(f"Разблокирован(а): {html.escape(hits[0]['name'] or key)}. Посты снова читаются.")
    await _redraw_author(key)


# Lines in one /list message. A rich message takes 500 blocks, and a list item
# is two, the item and the paragraph inside it: 300 subreddits are ~600. And
# 32768 characters, less the heading and the legend under the last part.
LIST_ITEMS = 200
LIST_CHARS = 30000


def _list_parts(lines: list[str]) -> list[list[str]]:
    """A platform's /list lines in as few rich messages as those limits allow,
    in order; one empty part for no lines, which says "— пусто"."""
    parts: list[list[str]] = [[]]
    size = 0
    for line in lines:
        cost = len(line) + len("<li></li>")
        if parts[-1] and (len(parts[-1]) >= LIST_ITEMS or size + cost > LIST_CHARS):
            parts.append([])
            size = 0
        parts[-1].append(line)
        size += cost
    return parts


@dp.message(Command("list"))
async def cmd_list(m: Message, command: CommandObject) -> None:
    """One message per platform, then the topics and subscriptions.

    Twenty chats and fifty subreddits in one list buried each under the other;
    `/list reddit` shows that platform alone.
    """
    if not await _admin_only(m):
        return
    # What is worth saying about a feed is the source adapter's call: only it
    # knows whether "live" or an access hash mean anything on its platform.
    described, legends, titles = describe_sources(), sources_legend(), source_titles()
    wanted = (command.args or "").strip().lower()
    if wanted and wanted not in described:
        await m.answer(
            f"Нет платформы «{html.escape(wanted)}». Есть: {', '.join(described) or '—'}."
        )
        return
    messages = []
    for name, lines in described.items():
        if wanted and name != wanted:
            continue
        # Counted from the feeds, not from the lines: a source is free to print
        # a header or a footnote of its own.
        count = sum(_platform(key) == name for key in titles)
        heading = (f"{PLATFORM_ICONS.get(name, '')}"
                   f" {html.escape(PLATFORM_NAMES.get(name, name))} ({count})")
        parts = _list_parts(lines)
        for n, part in enumerate(parts, 1):
            # The legend once, under the last part: it is about the whole list.
            last = n == len(parts)
            messages.append(
                f"<h3>{heading}{f' · {n}/{len(parts)}' if len(parts) > 1 else ''}</h3>"
                + (_ul(part) or "<p>— пусто</p>")
                + ("".join(f"<footer>{note}</footer>" for note in legends.get(name, []))
                   if last else "")
            )
    if not wanted:
        targets = store.list_targets()
        messages.append(
            f"<h3>Ветки ({len(targets)})</h3>"
            + (_ul(
                f"{html.escape(t['title'] or str(t['chat_id']))} · <code>{t['chat_id']}</code>"
                + (f" · ветка {t['thread_id']}" if t["thread_id"] else "")
                + (" · вакансии" if t["kind"] == "vacancies" else "")
                for t in targets
            ) or "<p>— пусто</p>")
            + f"<p><b>Личные подписки:</b> {len(store.list_subscribers())}</p>"
        )
    # A message per platform, or more than one for a long list: three hundred
    # subreddits are two, and put above the chats they would bury them.
    for page in messages:
        await _answer_rich(m, page)
