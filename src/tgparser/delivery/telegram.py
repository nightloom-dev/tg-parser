"""Telegram bot: management commands and notification delivery.

The single notification channel. Telegram is where the operators read the
feed, whichever platform an order was found on, so this is an output and
not a source — the core reaches it through core.notify and never imports
aiogram itself.

Delivery goes to the direct chats of the users: whoever pressed /start and
finished setting up (account.py, the user's side of the bot), is not paused,
stopped, banned or unreachable, and whose settings the post matches
(core/match.py) — and to the groups on a Team plan (groups.py), which are
matched the same way and read the card together.

«Отписал» is a button that writes: whoever wrote to the client says so on
their own card, which alone changes, and /stats counts it, one per mark, under
the order's feed — the number that says where the orders users actually went
for came from. /me counts it in the user's own numbers. A group's card has
«Беру» instead: whoever taps it first takes the order, the card says who to
everyone in the group, and only they can let it go.

«Блок» is the other, on an admin's own card only: an admin takes the order's
author for a bot, and from then on nothing that author posts on that platform
is read (see pipeline.sink).

The owner's view is at the end: /users, /user, /ban, /unban, /plan and
/broadcast, which queues one message for every user in the outbox, behind
the cards. The admins alone get the daily recap, the users and their cards
first.
"""

import asyncio
import dataclasses
import hashlib
import html
import json
import logging
import os
import re
import sqlite3
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable
from datetime import datetime, timedelta
from statistics import median
from typing import Any, NamedTuple

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ButtonStyle, ChatType, ParseMode
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramMigrateToChat,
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

from ..core import (
    config,
    facts,
    llm,
    logs,
    match,
    niches,
    notify,
    pipeline,
    registry,
    store,
    users,
)
from ..core.config import cfg
from . import account, billing, groups, outbox, texts

log = logging.getLogger(__name__)

# The delivery channel's own credentials. They live here rather than in the
# shared configuration so that a deployment reading only Reddit still needs
# exactly one Telegram secret — this one — and none of the reader's.
BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
# Only these user ids may run /add, /remove, /list, /stats and the rest of
# ADMIN_COMMANDS.
ADMINS = config.ids("ADMIN_IDS")
# Messages a second the outbox sends at most (outbox.Sender): under Telegram's
# thirty, which is "about", with room for the commands' answers, which do not
# go through it.
SEND_RATE_DEFAULT = 25.0


# The team's own Telegram accounts, which /support, «🛟 Поддержка» in the
# settings, /help and a banned user's notice send people to, unless
# SUPPORT_CONTACT names others.
SUPPORT_TEAM = ("x0Naezo", "unwinned")
# A Telegram username as SUPPORT_CONTACT may write it: bare, with an @, or as
# a t.me link. Telegram's own rule: 5 to 32 letters, digits and underscores,
# starting with a letter.
_HANDLE = re.compile(r"(?:@|(?:https?://)?t\.me/)?([A-Za-z][A-Za-z0-9_]{4,31})/?")


def support_team() -> list[str]:
    """Whom a user writes to with a question, a problem or a niche the bot
    does not have: the usernames in SUPPORT_CONTACT, separated by spaces or
    commas, or the team's own (SUPPORT_TEAM) when it names none. Each becomes
    a button that opens their chat, so anything that is not a username — an
    e-mail address, a typo — is left out rather than drawn as a dead link."""
    raw = os.environ.get("SUPPORT_CONTACT", "")
    named = [m.group(1) for part in re.split(r"[\s,]+", raw)
             if part and (m := _HANDLE.fullmatch(part))]
    return named or list(SUPPORT_TEAM)


def send_rate() -> float:
    """SEND_RATE, checked: a number from 1 to 30."""
    raw = os.environ.get("SEND_RATE", "").strip() or str(SEND_RATE_DEFAULT)
    try:
        rate = float(raw)
    except ValueError:
        raise SystemExit(f"SEND_RATE must be a number of messages a second, not {raw!r}") from None
    if not 1 <= rate <= 30:
        raise SystemExit(f"SEND_RATE must be from 1 to 30 (Telegram's limit), not {raw}")
    return rate


def validate() -> None:
    """Fail fast at startup rather than at first use."""
    config.req("BOT_TOKEN")
    if not ADMINS:
        raise SystemExit("ADMIN_IDS is empty: nobody could manage the bot")
    send_rate()


bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)


@dp.update.outer_middleware()
async def _in_their_language(handler: Callable[[Any, dict], Awaitable[Any]], event: Any,
                             data: dict) -> Any:
    """Every update is answered in the language of whoever made it
    (store.lang): their own, the group's for someone the bot does not know,
    and for a stranger in a DM the one their Telegram is in. What is written
    for somebody else — a card, a notice — names its reader's language where
    it is drawn."""
    who, chat = data.get("event_from_user"), data.get("event_chat")
    lang = texts.DEFAULT_LANG if who is None else store.lang(
        who.id, chat.id if chat else 0, account.speaks(who.language_code))
    with texts.use(lang):
        return await handler(event, data)


# Before anything else, a person writing or tapping in the DM faster than
# anybody could is held a while (account.pace).
dp.message.outer_middleware(account.pace)
dp.callback_query.outer_middleware(account.pace)
# Before any handler: whoever writes or taps was active just now, and a banned
# user is turned away (account.Gate).
dp.message.outer_middleware(account.Gate())
dp.callback_query.outer_middleware(account.Gate())
# Callback data of the «Отписал» button: `pitch:<order id>:<1 to mark, 0 to
# take back>`. What the tapped copy offered, not a toggle: a copy drawn before
# the last change — one /last drew, one an edit missed — must not undo it.
PITCH = "pitch:"
# And of «Блок»: `ban:<order id>:<1 to block its author, 0 to lift it>`, for
# the same reason. The author is read off the order, never off the button.
BAN = "ban:"
# «Беру» on a group's card: `take:<order id>:1` takes it, `:0` lets it go.
TAKE = "take:"
# What either of them carries after its prefix.
_INTENT_REF = re.compile(r"([0-9]{1,18}):([01])")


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
# The names under SOURCES this host reads, in that order: what /off and /on
# can switch.
source_names: Callable[[], list[str]] = list
# What those sources read now, as the start of the Post.source they stamp
# (registry.reads): a platform's name, and "mail:li" beside "mail" while the
# mailbox reads LinkedIn's alerts. The places a user may leave out (_places).
source_reads: Callable[[], list[str]] = list


def is_admin(m: Message) -> bool:
    return bool(m.from_user and m.from_user.id in ADMINS)


async def _admin_only(m: Message) -> bool:
    """Say no out loud. A bare `return` made the command look non-existent, and
    a new operator has no way to tell "not for you" from "typo".

    An admin's command is answered in the admin's DM alone. An admin is often
    in a customer's Team group, for support, and an answer goes to the chat
    the command was typed in: /users or /user there would show the whole
    group other users' names, plans and numbers, /last the admins' cards. So
    in a group nothing is shown and nothing done, only where it works."""
    if not is_admin(m):
        await m.answer(texts.ADMIN_ONLY)
        return False
    if m.chat.type != ChatType.PRIVATE:
        await m.answer("Команды админов работают только в личке со мной.")
        return False
    return True


# --- rendering ---------------------------------------------------------------

# Why stage 2 turned a post away (llm.REJECT_REASONS), in /stats; and on the
# doubtful card of an older order /last draws, stored with its reason when
# some reasons were kept rather than dropped.
REJECT_LABELS = {
    "not_niche": "не наша ниша: не разработка, дизайн или видео",
    "ad": "реклама",
    "self_promo": "самопиар, портфолио или резюме",
    "digest": "дайджест из нескольких вакансий",
    "no_task": "нет задачи, только обещание денег",
    "closed": "уже закрыто: исполнителя нашли",
    "no_pay": "без оплаты: бесплатно, за отзыв, тестовое, доля",
    # The code's own, not the prompt's (llm.NO_NICHE, llm.UNKNOWN_REASON): every
    # model let the post through and none named a niche of the catalog, and a
    # reason the code does not know, whose words are in the journal.
    "no_niche": "модели не назвали нишу из каталога",
    "unknown": "причина не из списка: слова модели - в журнале",
    # What an older prompt called things, still in the counters of the days it
    # ran: `not_dev` was `not_niche` while development was the only niche, and
    # a staff vacancy was turned away before vacancies were a section.
    "not_dev": "не разработка (старая причина)",
    "vacancy": "вакансия в штат (старая причина)",
    # Not stage 2's: an older pipeline's, for a staff vacancy whose post was
    # only a title, a company and a place. Such a vacancy is delivered now.
    "title_only": "вакансия без описания (старая причина)",
    # What the mailbox's header filter stops before a model sees the letter. In
    # the same rej:* buckets as stage 2's reasons — that is what makes "why so
    # few cards from a busy forum" a question /stats answers, not the log.
    "reply": "ответ в уже известной теме",
    "not_a_post": "дайджест или служебное письмо",
    "ours": "наш собственный пост",
    "no_topic": "письмо без id темы",
    "unpaid": "вопрос без упоминания оплаты",
    "unsigned": "письмо форума без подписи форума",
    "li_unsigned": "LinkedIn без подписи DKIM",
    "li_template": "незнакомое письмо LinkedIn",
    "li_empty": "алерт LinkedIn без вакансий",
    "li_block": "вакансия LinkedIn, не прочитанная из письма",
}


# Past this many the stack line says how many more: the card is for deciding,
# the whole list is in the text.
STACK_SHOWN = 5
# A card's title past this is cut at a word: it is the line a notification
# shows, and three lines of bold push the pay off a phone's first screen.
TITLE_CHARS = 70
# The longest label two buttons sharing a row show uncut on a phone, each in
# half its width.
HALF_ROW = 16
# What is needed, under the title: the first sentences of stage 2's retelling,
# this many at most and about this long — a phone shows them without a tap.
# The post's own words, whole, are folded under the card.
GIST_SENTENCES = 3
GIST_CHARS = 400
# Telegram's limit on a message, in UTF-16 units: the card is measured as the
# HTML it is sent as, which is longer than what Telegram counts.
CARD_LIMIT = 4096
# The post's own text is left out rather than shown as a stub this short.
QUOTE_MIN = 80
# Tier b with no reject reason: stage 2 found nothing to quote as the task.
NO_QUOTE = "в тексте не нашлось конкретной задачи"
_SENTENCE_END = re.compile(r"(?<=[.!?…])\s+")


def _written_title(payload: dict) -> str:
    """The title stage 2 wrote — `role` is what it wrote before it named the
    task — or nothing."""
    return " ".join(str(payload.get("title") or payload.get("role") or "").split())


def _title(payload: dict) -> str:
    """What the order is, in TITLE_CHARS at most, cut at a word with «…»; the
    section's name when stage 2 wrote none.

    Capped: it opens the card inside a <b>, and a title long enough for _clip to
    cut would leave that tag open — Telegram then takes nothing at all."""
    title = _written_title(payload)
    if not title:
        return texts.UNTITLED.get(facts.section(payload), texts.UNTITLED["order"])
    if len(title) > TITLE_CHARS:
        title = title[:TITLE_CHARS].rsplit(" ", 1)[0].rstrip(",;:—–-.") + "…"
    return title


def _units(text: str) -> int:
    """Length as Telegram counts it: UTF-16 units, so an emoji is two."""
    return len(text.encode("utf-16-le")) // 2


def _tags(payload: dict) -> str:
    """«💻 Разработка: Боты»: each niche the post is in, with its sub-niches
    when stage 2 could tell them."""
    return html.escape(texts.tags(payload.get("niches")))


# What a rate is paid per when a month of it is not what is written: the
# filters hold a month of it against the threshold (facts.PER_MONTH), and a
# card that says «$20/час» past «от $300» has to say why it came.
_RATES = ("hour", "day", "week", "year")


def _pay(payload: dict) -> str:
    """The budget or salary as written, under the section's icon, and what
    the filters read it as when that is not what is written: the dollars of
    another currency — «50 000 ₽ (≈ $550)» — and the month of a rate —
    «$20/час (≈ $3 200/мес)» — or of a vacancy's salary in another currency,
    whose dollars are always a month. Empty for a vacancy that names no salary: its
    card has nothing to say of it, where an order's says the budget is not
    named."""
    section = facts.section(payload)
    budget = payload.get("budget")
    if not budget:
        return "" if section == "vacancy" else texts.NO_BUDGET
    line = f"{texts.PAY_ICONS[section]} {html.escape(str(budget))}"
    usd, per = payload.get("budget_usd"), payload.get("budget_per")
    if not isinstance(usd, int | float) or isinstance(usd, bool) or usd <= 0:
        return line
    if per in _RATES or (section == "vacancy" and payload.get("currency") not in (None, "USD")):
        # A vacancy's dollars are a month of it whatever the unit written.
        line += f" ({texts.per_month(round(usd))})"
    elif payload.get("currency") not in (None, "USD"):
        line += f" (≈ {texts.money(round(usd))})"
    return line


def _what(payload: dict) -> str:
    """The card's second line, the one a reader decides on: «📝 Заказ · 💰
    $500». The section's word is left out under a title that is that word
    already."""
    section = texts.CARD_SECTIONS[facts.section(payload)] if _written_title(payload) else ""
    return " · ".join(p for p in (section, _pay(payload)) if p)


def _vacancy(payload: dict) -> str:
    """A vacancy's company, format and place, as far as stage 2 read them."""
    if facts.section(payload) != "vacancy":
        return ""
    parts = [f"🏛 {html.escape(str(c))}" if (c := payload.get("company")) else "",
             texts.WORK_FORMATS.get(str(payload.get("work_format")), ""),
             f"📍 {html.escape(str(where))}" if (where := payload.get("location")) else ""]
    return " · ".join(p for p in parts if p)


def _gist(text: str) -> str:
    """What is needed, in the first GIST_SENTENCES sentences of stage 2's
    retelling and about GIST_CHARS characters; whole sentences, and a cut
    with «…» only when the first one alone is longer."""
    text = " ".join(text.split())
    out = ""
    for sentence in _SENTENCE_END.split(text)[:GIST_SENTENCES]:
        if out and len(out) + 1 + len(sentence) > GIST_CHARS:
            break
        out = f"{out} {sentence}".strip()
    if len(out) > GIST_CHARS:
        out = out[:GIST_CHARS].rsplit(" ", 1)[0].rstrip(",;:—–-") + "…"
    return out


def _where(payload: dict) -> str:
    """«👽 Reddit · r/forhire · 🕐 29.09 20:28 МСК»: the platform, the feed
    and when, by the bot's clock and said so — the card is read in every
    zone. A forum's letters are named by the forum: that they came by mail
    is nobody's business but the reader's. A LinkedIn alert's are named
    LinkedIn and no more: the feed's title is the owner's saved search, whose
    place («Remote», «European Union») can contradict the card's own."""
    source = str(payload.get("source") or "")
    platform = source.partition(":")[0]
    title = source_titles().get(source)
    icon = PLATFORM_ICONS.get(platform, "🔗")
    if _place(payload) == texts.LINKEDIN:
        icon, title = texts.PLACES[texts.LINKEDIN]
    elif title:
        # A feed's title names its platform for the reports, where feeds of
        # every platform meet («HN · Who is hiring?»); here the line has just
        # named it.
        title = title.removeprefix(TITLE_PREFIXES.get(platform, ""))
    named = [texts.CARD_PLATFORMS.get(platform, PLATFORM_NAMES.get(platform))
             if platform != "mail" or not title else None, title]
    parts = [html.escape(p) for p in named if p]
    where = f"{icon} {' · '.join(parts)}" if parts else ""
    at = _moment(payload.get("posted_at"))
    return " · ".join(p for p in (where, f"🕐 {at} {_zone()}" if at else "") if p)


def _zone() -> str:
    """The bot's clock as a card names it: «МСК», or «UTC+5» for any other
    RECAP_TZ — an offset is read by everyone, a zone's letters by few."""
    if config.tz().key == "Europe/Moscow":
        return texts.MSK
    offset = datetime.now(config.tz()).utcoffset() or timedelta()
    minutes = round(offset.total_seconds() / 60)
    hours, rest = divmod(abs(minutes), 60)
    return f"UTC{'+' if minutes >= 0 else '−'}{hours}" + (f":{rest:02d}" if rest else "")


# A link into a chat with no public name: it opens only for its members.
_PRIVATE = "https://t.me/c/"
# How much of such a chat's title names its link among a post's other copies.
LINK_CHARS = 24


def _web(link: str) -> bool:
    return link.startswith(("https://", "http://"))


def _open_link(links: list[str]) -> str:
    """The link «Открыть пост» opens: the first copy anyone can open, and
    only when every copy is in a closed chat, the first of those. Nothing
    when there is no web link: Telegram refuses a whole message over one
    button URL it does not like."""
    web = [u for u in links if _web(u)]
    return next((u for u in web if not u.startswith(_PRIVATE)), web[0] if web else "")


def _link_name(link: str) -> str:
    """A copy of the post, named by where it is: «@chat», «r/forhire», «HN»,
    the site — and a chat with no public name by its title when it is one
    the bot reads, so a member knows it for theirs, or «закрытый чат»."""
    host, _, path = link.partition("://")[2].partition("/")
    host = host.removeprefix("www.").lower()
    first = path.split("/")
    if link.startswith(_PRIVATE):
        title = source_titles().get(f"telegram:-100{first[1]}") if len(first) > 1 else None
        if title:
            title = title.removeprefix(TITLE_PREFIXES.get("telegram", ""))
            return title if len(title) <= LINK_CHARS else title[:LINK_CHARS - 1].rstrip() + "…"
        return texts.PRIVATE_CHAT
    if host == "t.me" and first[0]:
        return "@" + first[0]
    if host.endswith("reddit.com") and len(first) > 1 and first[0] == "r":
        return f"r/{first[1]}"
    if host == "news.ycombinator.com":
        return "HN"
    return host or link


def _place(payload: dict) -> str:
    """Where a post came from, as a user's own numbers file it and their
    settings leave it out (texts.PLACES): its platform — or LinkedIn, whose
    alerts come by mail and are no forum's."""
    source = str(payload.get("source") or "")
    if source == LINKEDIN or source.startswith(LINKEDIN + ":"):
        return texts.LINKEDIN
    return source.partition(":")[0]


def _places(reads: list[str]) -> list[str]:
    """The places a user may leave out (account.places): those of what this
    host reads (`reads`, registry.reads), in texts.PLACES' order — LinkedIn
    only while the mailbox reads its alerts. With nothing given, as before
    main() wires it in, every place."""
    if not reads:
        return list(texts.PLACES)
    read = {_place({"source": prefix}) for prefix in reads}
    return [p for p in texts.PLACES if p in read]


def _places_of(payload: dict) -> list[str]:
    """Every place an order came from: its own, then those of the reposts
    folded into it since (`also_from`, store.append_link), each once. A user
    who left out one of them still gets it from another."""
    also = payload.get("also_from")
    sources = [payload.get("source"), *(also if isinstance(also, list) else [])]
    found = [_place({"source": source}) for source in sources]
    return list(dict.fromkeys(p for p in found if p))


def _moment(at: object) -> str:
    """dd.mm HH:MM, or nothing.

    A moment rather than "40 min ago": the card is read and redrawn long after
    it was sent, and a moment stays true. Guarded: a feed that hands over
    milliseconds must cost the time, not the card."""
    if not (isinstance(at, int | float) and at > 0):
        return ""
    try:
        return f"{datetime.fromtimestamp(at, config.tz()):%d.%m %H:%M}"
    except (ValueError, OverflowError, OSError):
        return ""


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
    """Who blocked the author, and when: an admin's card only. Escaped HTML,
    empty with no block."""
    if not ban:
        return ""
    line = f"🚫 Автор в блоке: блок от {html.escape(str(ban.get('by_name') or 'админ'))}"
    return line + (f" · {at}" if (at := _moment(ban.get("at"))) else "")


def _bot_line(payload: dict) -> str:
    """«🤖 Вероятность, что автор - бот: 90% · нет @имени, новый аккаунт»: what
    bots.judge made of whoever wrote the post. Empty where it was not asked."""
    bot = payload.get("bot")
    if not isinstance(bot, dict) or not isinstance(bot.get("chance"), int):
        return ""
    signs = ", ".join(texts.BOT_SIGNS[s] for s in bot.get("signs") or () if s in texts.BOT_SIGNS)
    return texts.BOT_CHANCE.format(n=bot["chance"]) + (f" · {signs}" if signs else "")


def _quote(text: str, room: int) -> str:
    """The post's own words, folded, in at most `room` UTF-16 units of HTML:
    cut with «…» when they do not fit, and nothing when what would fit is
    too little to be worth unfolding. Cut before escaping, then measured
    again, since escaping only lengthens it."""
    head = f"{texts.ORIGINAL}\n<blockquote expandable>"
    tail = "</blockquote>"
    room -= _units(head) + _units(tail)
    text = text.strip()
    body = html.escape(text)
    if _units(body) > room:
        # The longest start whose escaped form, with «…», fits — bisected,
        # since escaping makes one character five and leaves the next one.
        lo, hi = 0, len(text)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if _units(html.escape(text[:mid].rstrip()) + "…") <= room:
                lo = mid
            else:
                hi = mid - 1
        if lo < QUOTE_MIN:
            return ""
        body = html.escape(text[:lo].rstrip()) + "…"
    return f"{head}{body}{tail}"


_DASHES = str.maketrans("—–", "--")


def _hyphens(value: Any) -> Any:
    """A long dash as a plain hyphen, in a text or in each of a list's: the
    bot writes none (tests/test_ux.py, NEVER)."""
    if isinstance(value, str):
        return value.translate(_DASHES)
    if isinstance(value, list):
        return [_hyphens(item) for item in value]
    return value


def _in_language(payload: dict) -> dict:
    """`payload` with stage 2's words in the language in use: its English
    (llm.WRITTEN, under "_en") in place of the Russian for a reader in
    English, wherever the English came: an order stored before stage 2 wrote
    English, or an answer that left a key out, keeps its Russian. The pay
    only where the Russian is there too: the facts are read from it, and a
    budget facts.read found none in is not brought back by its English."""
    if texts.lang() == texts.DEFAULT_LANG:
        return payload
    return {**payload, **{
        key: twin for key in llm.WRITTEN
        if (twin := payload.get(key + llm.ENGLISH)) and (key != "budget" or payload.get(key))}}


def render(
    payload: dict, links: list[str], text: str | None = None, *, admin: bool = False,
    ban: dict | None = None, notes: Iterable[str] = (),
) -> str:
    """The card, in HTML within Telegram's limit and in the language in use
    (texts.use): what, then the section and how much — the two lines a
    notification shows — a vacancy's company, format and place, which niche,
    what is needed, where it is from — and the post's own words (`text`,
    orders.text) folded at the bottom, cut to fit. The post itself is a
    button: _keyboard.

    `admin` draws what only an admin's card says: why a card nobody else got
    was held back, and `ban`, store.blocked() of its author. `notes` are
    escaped HTML lines /last adds under the tags."""
    e = lambda v: html.escape(str(v))  # noqa: E731
    # What stage 2 wrote reads like the bot's own words: a plain hyphen where
    # it put a long dash, and in the reader's language. The post's own
    # (`text`) are quoted as posted.
    payload = {key: _hyphens(value) for key, value in _in_language(payload).items()}
    head = [f"<b>{e(_title(payload))}</b>", _what(payload), _vacancy(payload), _tags(payload)]
    if payload.get("tier") == "b":
        # Only /last draws a doubtful card (match.UNSENT_TIERS): it says why
        # the admin is seeing what nobody else was sent.
        reason = REJECT_LABELS.get(payload.get("reject"), NO_QUOTE)
        head.append(f"🤔 <i>Спорное - подписчикам не уходит: {e(reason)}</i>")
    if hidden := payload.get("hidden"):
        # An order an older version stored and kept from every chat.
        head.append(f"🙈 <i>Не доставлено: {e(hidden)}</i>")
    if admin and not match.niches_of(payload):
        head.append("🧩 <i>Без ниши - никому не уходит</i>")
    head += notes
    body = []
    if payload.get("title_only"):
        body.append(texts.TITLE_ONLY)
    elif desc := str(payload.get("description") or "").strip():
        body.append(e(_gist(desc)))
    if stack := payload.get("stack"):
        more = f" +{len(stack) - STACK_SHOWN}" if len(stack) > STACK_SHOWN else ""
        body.append(f"🛠 {e(', '.join(map(str, stack[:STACK_SHOWN])))}{more}")
    if flags := payload.get("red_flags"):
        body.append("⚠️ " + e(" · ".join(map(str, flags))))
    # Who posted it — unless that is the company the line above has named.
    client = str(payload.get("client") or "").strip()
    if client.casefold() == str(payload.get("company") or "").strip().casefold():
        client = ""
    foot = [f"👤 {e(client)}" if client else "", _bot_line(payload), _where(payload)]
    opened = _open_link(links)
    if opened.startswith(_PRIVATE):
        foot.append(texts.PRIVATE_POST)
    # The marks before the links: _clip drops lines from the end, and a card
    # with a long run of reposts must lose links before it loses its block.
    if admin:
        foot.append(_banned(ban))
    others = [u for u in links if u != opened]
    if others:
        # Two copies in one place are «@chat» and «@chat 2»: a name each.
        met: Counter[str] = Counter()

        def named(link: str) -> str:
            name = _link_name(link)
            met[name] += 1
            return name if met[name] == 1 else f"{name} {met[name]}"

        foot.append(texts.reposts(len(others), [
            f'<a href="{e(u)}">{e(named(u))}</a>'
            for u in others[:texts.REPOSTS_SHOWN] if _web(u)]))
    # A blank line between the blocks, carried by the block's first line rather
    # than a line of its own: _clip drops whole lines, and a gap must go with them.
    lines: list[str] = []
    for block in (head, body, foot):
        if block := [line for line in block if line]:
            lines += [("\n" if lines else "") + block[0], *block[1:]]
    card = _clip(lines)
    # The post's own words last, in whatever room is left. Without them — an
    # order from before they were kept — the description is folded whole
    # where the gist cut it short. A title-only post has none: its words are
    # the listing's title, company and place, which the card already says.
    original = "" if payload.get("title_only") else text or ""
    if not original and not payload.get("title_only") and \
            (desc := str(payload.get("description") or "").strip()):
        if _gist(desc) != " ".join(desc.split()):
            original = desc
    if original and (quote := _quote(original, CARD_LIMIT - _units(card) - 2)):
        card += "\n\n" + quote
    return card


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
    with fifty subreddits was the chats, the subscriptions and the hint underneath.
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
    order_id: int, payload: dict, links: list[str], *, marked: bool = False,
    admin: bool = False, ban: dict | None = None, group: bool = False,
    holder: str | None = None,
) -> InlineKeyboardMarkup | None:
    """The post: what a card is opened for, as a button — a thumb finds a
    button where it misses a link inside a line of text. Beside it «Отписал»,
    the viewer's own mark (`marked`): one row, one card a line shorter in a
    busy chat. On an admin's card with «Блок» — when the order knows its
    author — the two marks get a row of their own under the post, since three
    buttons to a row would cut the labels short; so do two that would not fit.

    A group's card has «Беру» in their place, or who took it (`holder`),
    whose tap lets it go.

    The link is the copy anyone can open, when there is one (_open_link)."""
    row = []
    if opened := _open_link(links):
        row.append(InlineKeyboardButton(text=texts.POST_BUTTON, url=opened))
    rows = [row] if row else []
    if order_id and group:
        rows.append([InlineKeyboardButton(
            text=texts.taken_button(holder) if holder else texts.TAKE_BUTTON,
            callback_data=f"{TAKE}{order_id}:{0 if holder else 1}",
            style=ButtonStyle.SUCCESS if holder else None,
        )])
    elif order_id:
        after = [InlineKeyboardButton(
            text=texts.PITCHED_BUTTON if marked else texts.PITCH_BUTTON,
            callback_data=f"{PITCH}{order_id}:{0 if marked else 1}",
            style=ButtonStyle.SUCCESS if marked else None,
        )]
        if admin and _author(payload):
            after.append(InlineKeyboardButton(
                text="🔓 Разблокировать" if ban else "🚫 Блок",
                callback_data=f"{BAN}{order_id}:{0 if ban else 1}",
            ))
        if row and len(after) == 1 and max(len(b.text) for b in row + after) <= HALF_ROW:
            row += after
        else:
            rows.append(after)
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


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
    # Vacancies, the section of staff jobs: a card of their own, marked as one.
    ("vacancies", "вакансий"),
    # Of the three above, the ones an older version's filter stored and sent
    # nowhere. Nothing counts it now; the days before still show it.
    ("hidden", "скрыто фильтром"),
    # Cards stage 2 filled in no title, stack or description for, made of the
    # post's own text instead (pipeline._from_text). Each is counted where its
    # card went too, or as a duplicate; a number that grows says the prompt
    # stopped filling those fields.
    ("empty", "пустых разборов"),
    # New cards stage 2 named no niche of the catalog for (pipeline._publish):
    # a number that grows says the prompt stopped naming them.
    ("no_niche", "без ниши"),
    # The first messages an older version drafted for the cards. Nothing
    # counts it now; the days before still show it.
    ("replies", "черновиков"),
    # «Отписал» pressed, one per user's mark, filed on the day the order came:
    # how often users went for this range's orders, not only how many were found.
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
    # Cards the outbox gave up on, one per user it failed for, on the day it
    # did: tried and tried again, or refused by Telegram as they were.
    ("undelivered", "карточек не дошло"),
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
    "boards": (
        ("Доска", None),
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
    "telegram": "Telegram", "reddit": "Reddit", "hn": "Hacker News", "boards": "Доски вакансий",
    "mail": "Почта",
}
# On the heading of a platform's /list: once, rather than on each of its lines.
PLATFORM_ICONS = {"telegram": "💬", "reddit": "👽", "hn": "🟧", "boards": "📋", "mail": "📬"}
# The LinkedIn alerts' feeds, `mail:li` and `mail:li:<alert id>`
# (sources/mail/linkedin.SOURCE): a card names them LinkedIn, see _where.
LINKEDIN = "mail:li"
# What a platform's feed titles start with, when they name it: dropped on a
# card, after the platform's own name (_where).
TITLE_PREFIXES = {"hn": "HN · "}
# The platform's own counters (store.bump_platform), in the order they happen.
# `err:<kind>` rows are spelled out separately, from ERROR_LABELS.
OPS_LABELS = {
    "reddit": (
        ("poll", "опросов"),
        ("poll_fail", "неудачных"),
        ("requests", "запросов"),
        ("usd_micro", "потрачено"),
        ("fetched", "постов получено"),
        ("fresh", "новых"),
        ("off", "сабреддитов отключено, не находятся"),
        # Of the Arctic Shift reader, while it was the one that is on.
        ("late", "архив прочитал позже"),
        ("removed", "скрыто Reddit"),
        ("approved", "одобрено позже"),
        ("foreign", "не из того сабреддита"),
        ("gap", "разрывов, посты потеряны"),
        ("stale", "старых пропущено"),
        # Kept for the days of the Atom-feed reader: its pages, the job
        # subreddits' narrow feed, and before paging, a listing that turned
        # over faster than it was read.
        ("pages", "страниц"),
        ("jobs_pass", "проходов узкой ленты"),
        ("jobs_fail", "неудачных проходов узкой ленты"),
        ("jobs_late", "найдено узкой лентой"),
        ("short", "выдача короче интервала"),
    ),
    "hn": (
        ("poll", "опросов"),
        ("poll_fail", "неудачных"),
        ("fetched", "комментариев получено"),
        ("fresh", "новых"),
        ("no_thread", "тред за месяц не найден"),
    ),
    "boards": (
        ("poll", "опросов"),
        ("poll_fail", "неудачных"),
        ("unchanged", "лента не менялась"),
        ("fetched", "вакансий в лентах"),
        ("fresh", "новых"),
        ("old", "висели до первого чтения"),
        ("lost", "пришли слишком старыми, потеряны"),
        ("gap", "разрывов ленты, вакансии потеряны"),
        ("unreadable", "записей не разобрать"),
        ("quiet", "доска затихла"),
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
    "429": "429", "5xx": "5xx", "busy": "перегружен", "antibot": "анти-бот",
    "timeout": "таймаут", "net": "сеть", "notfeed": "не лента", "redirect": "редирект",
    "fatal": "отказ", "error": "прочее", "imap": "IMAP", "other": "не почтовые",
    "notjson": "не JSON", "parse": "не разобрать",
    # Monid's, by the call: its own failure told from the provider's behind it.
    "monid": "сбой Monid", "408": "провайдер не успел", "failed": "вызов сорвался",
    "slow": "не дождались ответа", "refused": "маршрут отказал", "noroute": "маршрут убран",
    "price": "дороже лимита",
    "missing": "ничего не нашлось",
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
# funnel: at the end of one long line they were lost. What an older filter hid,
# reposts, blocked authors and the drop gate are by design; no verdict and no
# delivery may be an order lost, and say so.
OFF_FEED = ("hidden", "dupes", "blocked", "dropped")
LOST = ("unparsed", "failed", "undelivered")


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
    product: dict | None = None,
) -> list[list]:
    """One report shared by /stats and the daily recap: the users and their
    cards (`product`, product_numbers over the same days), the totals, then
    one message per platform, each in the columns that fit it. `models` is
    store.llm_stats over the same days: who answered, and what the reserve cost.

    It used to be one table of 25 rows shared round-robin between platforms,
    which at twenty chats and fifty subreddits showed half of neither.
    """
    order = {name: i for i, name in enumerate(cfg.sources)}
    platforms = sorted({_platform(s) for s in data} | set(ops),
                       key=lambda p: (order.get(p, len(order)), p))
    return ([render_product(header, product)] if product is not None else []) + [
        _overview(header, data, payloads, note, models or {})] + [
        render_platform_stats(
            p, f"{PLATFORM_NAMES.get(p, p)} · {header}",
            {s: c for s, c in data.items() if _platform(s) == p}, ops.get(p, {}), titles, {},
        )
        for p in platforms
    ]


def product_numbers(first_day: str, last_day: str, data: dict[str, dict[str, int]]) -> dict:
    """What the product block reads over an inclusive range of days: the
    users (store.user_counts) and who paused, stopped, blocked the bot or came
    back (store.user_stats), everyone's cards and marks by section and niche
    (store.all_user_numbers), what the outbox gave up on or dropped, and the
    cards it gave up on, from the feeds' `undelivered` in `data`."""
    return {
        "users": store.user_counts(first_day, last_day),
        "moves": store.user_stats(first_day, last_day),
        "funnel": store.setup_funnel(first_day, last_day),
        "cards": store.all_user_numbers(first_day, last_day),
        "spread": store.card_spread(first_day, last_day),
        "flooded": store.flooded(first_day, last_day, FLOOD_PER_DAY),
        "quiet": len(store.quiet_users(*_quiet_days(last_day))),
        "lag": store.lag_stats(first_day, last_day),
        "commands": store.command_stats(first_day, last_day),
        "delivery": store.delivery_stats(first_day, last_day),
        "undelivered": sum(counters.get("undelivered", 0) for counters in data.values()),
        "groups": store.group_counts(first_day, last_day),
    }


# Cards to one user in one day from which the feed is counted as too much to
# read: a number to watch, not a limit — nothing is held back at it.
FLOOD_PER_DAY = 50
# The least days a feed has to stay empty to be called quiet: a day without a
# card is a slow day, a week without one is settings nothing posted fits.
QUIET_DAYS = 7


def _quiet_days(last_day: str) -> tuple[str, str]:
    """The days a quiet feed is looked for over: the last QUIET_DAYS up to
    the report's last, whatever the report covers — the same week /users
    тихие lists, so the count and the list are of the same people."""
    week = (datetime.strptime(last_day, "%Y-%m-%d")
            - timedelta(days=QUIET_DAYS - 1)).strftime("%Y-%m-%d")
    return week, last_day


def _funnel(reached: list[int]) -> str:
    """«закончили 22 из 40 (55%) · остановились на шаге: /start 5 · ниши 8 ·
    сводка 5»: of those who joined, how many finished the setup, and for the
    rest the furthest step each saw — the step /user names for that person.
    `reached[i]` is how many got at least as far as step i, so those who
    stopped at it are the ones the next step is short of."""
    names = texts.SETUP_STEPS
    done, new = reached[-1], reached[0]
    share = f" ({found})" if (found := _share(done, new)) != NO_SHARE else ""
    stops = [f"{names[i]} {reached[i] - reached[i + 1]}"
             for i in range(len(reached) - 1) if reached[i] > reached[i + 1]]
    return (f"закончили {done} из {new}{share}"
            + (" · остановились на шаге: " + " · ".join(stops) if stops else ""))


# The speeds the product block says a place's cards by: within five minutes,
# an hour, six — each the share that took no longer (store.LAG_BUCKETS).
LAG_COLUMNS = (("≤5 мин", ("1m", "5m")), ("≤1 ч", ("1m", "5m", "15m", "1h")),
               ("≤6 ч", ("1m", "5m", "15m", "1h", "6h")))


def _lag_table(lag: dict[str, dict[str, int]]) -> InputRichBlockTable:
    """How long the cards took from post to reader: every place together,
    then each on its own, the ones the bot names first."""
    total: Counter = Counter()
    for buckets in lag.values():
        total.update(buckets)
    known = [(f"{icon} {name}", lag[key]) for key, (icon, name) in texts.PLACES.items()
             if key in lag]
    other = [(key or "-", lag[key]) for key in sorted(lag) if key not in texts.PLACES]
    cells = [[_cell(name, first=i == 0, header=True)
              for i, name in enumerate(("Скорость", "Карточек", *(c for c, _ in LAG_COLUMNS)))]]
    for name, buckets in [("Все", dict(total)), *known, *other]:
        cards = sum(buckets.values())
        within = [sum(buckets.get(b, 0) for b in upto) for _, upto in LAG_COLUMNS]
        # Too few cards for a share: how many of them, which a share of three
        # would only dress up.
        cells.append([_cell(name, first=True), _cell(str(cards)), *(
            _cell(found if (found := _share(n, cards)) != NO_SHARE else str(n))
            for n in within)])
    return InputRichBlockTable(cells=cells, is_bordered=True, is_striped=True)


# The fewest a share is taken of: under it one person moves the number by
# five points or more, and it reads as a finding when it is one user's week.
MIN_BASE = 20
# In a share's place when there is none to say.
NO_SHARE = "-"


def _share(part: int, whole: int) -> str:
    """«55%» of at least MIN_BASE, when the part is no more than the whole —
    marks are counted on the day of the tap and cards on the day they came,
    so a day can hold more marks than cards — and «—» otherwise: the two
    numbers stand beside it either way."""
    if whole < MIN_BASE or part > whole:
        return NO_SHARE
    return f"{round(100 * part / whole)}%"


def _of(part: int, whole: int) -> str:
    """«3 (60%)» of enough, «3» of a few: a count with its share."""
    return f"{part} ({found})" if (found := _share(part, whole)) != NO_SHARE else str(part)


def render_product(header: str, product: dict) -> list:
    """The product block, the report's first message: how many users there
    are and came; whose feed is on now; who was sent a card, came to the bot
    themselves and pressed «Отписал» over the period; how many times anyone
    paused, stopped, blocked the bot or came back; how far the new ones got
    through the setup; the cards and the marks, in all, by section and by
    niche, with the share marked; how the cards were shared out; how fast
    they came; and the messages the outbox gave up on or dropped."""
    u, numbers = product["users"], product["cards"]
    reached = product.get("funnel") if u["new"] else None
    blocks: list = [InputRichBlockSectionHeading(text=f"Пользователи · {header}", size=2)]
    blocks.append(InputRichBlockParagraph(text=[
        RichTextBold(text="Пользователи: "),
        f"всего {u['total']} · новых {u['new']}"
        # Said by the funnel under it, when there is one.
        + (f" (настроили {u['new_set_up']})" if u["new"] and not reached else ""),
    ]))
    now = [f"лента включена у {u['gets_cards']}"] + [
        f"{label} {u[key]}" for key, label in texts.USER_STATES if u.get(key)]
    blocks.append(InputRichBlockParagraph(text=[RichTextBold(text="Сейчас: "), " · ".join(now)]))
    marked = u.get("marked", 0)
    blocks.append(InputRichBlockParagraph(text=[
        RichTextBold(text="За период: "),
        f"карточка пришла {u['got_cards']} · сами заходили {u.get('used', 0)} · "
        f"отмечали «Отписал» {marked}"]))
    if (g := product.get("groups")) and (g["total"] or g["waiting"]):
        blocks.append(InputRichBlockParagraph(text=[
            RichTextBold(text="Группы (Team): "), texts.groups_summary(g, "за период")]))
    moves = product.get("moves", {})
    blocks.append(InputRichBlockParagraph(text=[
        RichTextBold(text="Уходы и возвраты, раз: "),
        " · ".join(f"{label} {moves.get(key, 0)}" for key, label in texts.USER_MOVES)]))
    if reached:
        blocks.append(InputRichBlockParagraph(text=[
            RichTextBold(text="Настройка новых: "), _funnel(reached)]))

    rows = [("Всего", "")] + [
        (f"{icon} {name}", f":{key}") for key, (icon, name, _) in texts.SECTIONS.items()
    ] + [(f"{n.icon} {n.label}", f":niche:{n.key}") for n in niches.CATALOG]
    cells = [[_cell(name, first=i == 0, header=True)
              for i, name in enumerate(("Карточки", "Доставлено", "Отписал", "Доля"))]]
    for name, suffix in rows:
        got, pitched = numbers.get(f"cards{suffix}", 0), numbers.get(f"pitched{suffix}", 0)
        if suffix and not (got or pitched):
            continue
        cells.append([_cell(name, first=True), _cell(str(got)), _cell(str(pitched)),
                      _cell(_share(pitched, got))])
    if numbers.get("cards") or numbers.get("pitched"):
        blocks.append(InputRichBlockTable(cells=cells, is_bordered=True, is_striped=True))
    else:
        blocks.append(InputRichBlockParagraph(text="Карточек за период не было."))
    each = []
    if spread := product.get("spread"):
        # A median of three is two of them: the few are said as they are.
        each.append(" · ".join(map(str, spread)) if len(spread) < SPREAD_LISTED
                    else f"медиана {round(median(spread))}, максимум {max(spread)}")
        each.append(f"от {FLOOD_PER_DAY} в день: {product.get('flooded', 0)}")
    if u["gets_cards"] and "quiet" in product:
        each.append(f"без карточек {QUIET_DAYS} дн.: {product['quiet']}")
    if each:
        blocks.append(InputRichBlockParagraph(text=[
            # The few are listed, one number a person, and said to be.
            RichTextBold(text=(
                f"Карточек у каждого из получавших ({len(spread)} чел.): "
                if spread and len(spread) < SPREAD_LISTED
                else f"Карточек на получавшего ({len(spread)} чел.): " if spread
                else "Лента: ")), " · ".join(each)]))
    if lag := product.get("lag"):
        blocks.append(_lag_table(lag))
    if commands := product.get("commands"):
        names = [name for name, _ in PUBLIC_COMMANDS]
        blocks.append(InputRichBlockParagraph(text=[
            RichTextBold(text="Команды: "),
            " · ".join(f"/{name} {commands[name]}" for name in names if commands.get(name))]))

    lost, skipped = product["delivery"].get("delivery:lost", 0), \
        product["delivery"].get("delivery:skipped", 0)
    cards_lost = product["undelivered"]
    if lost or cards_lost:
        other = max(lost - cards_lost, 0)
        blocks.append(InputRichBlockParagraph(text=[
            RichTextBold(text="⚠️ Не доставлено: "),
            f"карточек {cards_lost}" + (f" · других сообщений {other}" if other else ""),
        ]))
    if skipped:
        blocks.append(InputRichBlockParagraph(text=[
            RichTextBold(text="Пропущено: "),
            (f"{skipped} - получатель с тех пор на паузе, остановил бота, забанен или "
             "заблокировал его"),
        ]))
    blocks.append(InputRichBlockFooter(
        text="«Сами заходили» - писали боту или нажимали кнопку. Доля - отметки «Отписал» за "
        f"эти дни к карточкам за эти же дни, от {MIN_BASE} карточек. По нишам сумма может "
        "быть больше итога: карточка идёт в каждую нишу получателя."
        + (f" Без карточек {QUIET_DAYS} дн. - с нами дольше недели, лента сейчас включена: "
           "/users тихие." if product.get("quiet") else "")
        + (" Скорость - от публикации поста до карточки, без первых карточек после "
           "настройки." if product.get("lag") else "")
        + " Удержание по неделям - /stats когорты."
    ))
    return blocks


# Up to how many users the cards each was sent are listed one by one, where
# a median and a maximum would be the same two or three numbers again.
SPREAD_LISTED = 5
# How many weeks of joining /stats когорты goes back.
COHORT_WEEKS = 8


def render_cohorts(rows: list[dict]) -> list:
    """/stats когорты: the users by the week they joined — how many came, set
    up, came back themselves a week and a month later, and have the feed on
    now."""
    blocks: list = [InputRichBlockSectionHeading(text="Удержание по неделям прихода", size=2)]
    if not any(row["joined"] for row in rows):
        blocks.append(InputRichBlockParagraph(
            text=f"За {len(rows)} нед. никто не пришёл."))
        return blocks

    def back(row: dict, key: str) -> str:
        return "-" if row[key] is None else _of(row[key], row["joined"])

    cells = [[_cell(name, first=i == 0, header=True) for i, name in enumerate(
        ("Неделя", "Пришло", "Настроили", "Заходили, 2-я нед.", "Заходили, 5-я нед.",
         "Лента вкл."))]]
    for row in rows:
        if not row["joined"]:
            continue
        cells.append([
            _cell(f"{_day(row['first'])}-{_day(row['last'])}" + (" (идёт)" if row["open"] else ""),
                  first=True),
            _cell(str(row["joined"])), _cell(_of(row["set_up"], row["joined"])),
            _cell(back(row, "week2")), _cell(back(row, "week5")),
            _cell(_of(row["now"], row["joined"]))])
    blocks.append(InputRichBlockTable(cells=cells, is_bordered=True, is_striped=True))
    blocks.append(InputRichBlockFooter(
        text="Неделя - с понедельника по воскресенье. «Заходили» - писали боту или нажимали "
        "кнопку, в том числе «Отписал», на 8-14-й и 29-35-й день (день /start - первый); "
        "«-» - эти дни ещё не прошли. Переход по ссылке из карточки бот не видит, так что "
        "настоящее удержание - между «заходили» и «лента вкл.». Доли - от пришедших, от "
        f"{MIN_BASE} человек."))
    return blocks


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
            text="Заказы и вакансии уходят подписчикам в личку, спорные - никому, "
            "их видно в /last. "
            "«Отписали» - сколько раз нажали «Отписал», по дню, когда заказ пришёл."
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
        (_short(model), n, _tokens(tokens[model]) if tokens.get(model) else "-")
        for model, n in sorted(answers.items(), key=lambda kv: (-kv[1], kv[0]))
    ]
    summary = f"всего {total}"
    if reserve := counters.get("llm-reserve", 0):
        # "0%" read as "the reserve took nothing" while it was paid for.
        share = round(100 * reserve / total)
        summary += f" · резерв {reserve} ({share or '<1'}%)"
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


def _ops(platform: str, ops: dict[str, int]) -> list[tuple[str, int | str]]:
    """The platform's own counters: polls, cycles, then errors by kind. Money
    is counted in millionths of a dollar, the counters being whole numbers,
    and shown in dollars."""
    return [(label, f"${ops[kind] / 1e6:.2f}" if kind == "usd_micro" else ops[kind])
            for kind, label in OPS_LABELS.get(platform, ()) if ops.get(kind)] + [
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

def _readers(payload: dict, came_from: list[str] | None = None) -> list[users.User]:
    """The readers a card goes to: every user who gets cards at all
    (store.active_users: set up, and not paused, stopped, banned or
    unreachable), and every group on a group's plan the bot may write in
    (store.active_groups), one of whose profiles the post matches
    (core/match.py), for a post that came from `came_from` (where it did, by
    default). The one place that decides who a card is for; how soon and how
    many a day is their plan's (`_queue`)."""
    if not match.deliverable(payload):
        return []
    came_from = _places_of(payload) if came_from is None else came_from
    read = _host_places()
    return [reader for reader in [*store.active_users(), *store.active_groups()]
            if match.wants(reader, payload, came_from, read)]


def _destinations(payload: dict) -> list[int]:
    """The readers a card goes to (`_readers`), by chat id — a user's DM, a
    group's chat."""
    return [user.id for user in _readers(payload)]


def _host_places() -> list[str]:
    """The places this host reads (account.places), which a profile that
    keeps none of them is matched without."""
    return account.places()


def _queue(order_id: int, readers: list[users.User]) -> int:
    """The card of `order_id` owed to `readers`, each as their plan has it:
    at once, or after the plan's delay — and never past its cards a day. A
    card over that is counted `capped` in the reader's numbers, and the first
    of a day queues the line that says so, after the cards it follows. How
    many cards were queued; the sender is woken by the caller."""
    at, batch, queued = time.time(), f"order:{order_id}", 0
    later: dict[int, list[int]] = {}
    for reader in readers:
        allows = reader.allows
        if allows.daily is not None and not store.owed(order_id, reader.id) \
                and store.cards_on(reader.id, at + allows.delay) >= allows.daily:
            with texts.use(reader.lang):
                notice = billing.message(texts.capped_notice(allows.daily))
            store.capped(reader.id, notice, at + allows.delay)
            continue
        later.setdefault(allows.delay, []).append(reader.id)
    for delay, ids in later.items():
        queued += store.outbox_add(ids, batch=batch, order_id=order_id,
                                   not_before=at + delay if delay else 0)
    return queued


async def _send(
    chat_id: int, thread_id: int, text: str, markup: InlineKeyboardMarkup | None = None,
) -> Message | None:
    try:
        return await _send_strict(chat_id, thread_id, text, markup)
    except TelegramBadRequest:
        log.exception("send failed for %s/%s", chat_id, thread_id)
    return None


async def _send_strict(
    chat_id: int, thread_id: int, text: str, markup: InlineKeyboardMarkup | None = None,
) -> Message | None:
    """_send, but a request Telegram refuses as such is raised
    (TelegramBadRequest) rather than logged: for alert, which has to tell a
    text Telegram will never take from an admin it cannot reach now."""
    try:
        return await bot.send_message(
            chat_id, text,
            message_thread_id=thread_id or None,
            link_preview_options=NO_PREVIEW,
            reply_markup=markup,
        )
    except TelegramRetryAfter as exc:
        # Bursty by nature, and worth a line each: a feed running ten minutes
        # late looks like a slow source until the log says who is throttling.
        log.warning("throttled by Telegram on %s/%s, waiting %ss",
                    chat_id, thread_id, exc.retry_after)
        await asyncio.sleep(exc.retry_after + 1)
        return await _send_strict(chat_id, thread_id, text, markup)
    except TelegramForbiddenError:
        # The user blocked the bot, or it was kicked from a group a command was
        # answered in. A user is marked unreachable and sent nothing more until
        # they write again; counted, not alerted — with many users, one alert
        # each would bury the alerts that matter. Nothing here sends anything,
        # which is also what keeps alert(), which sends through this function,
        # from chasing its own tail over an admin who blocked the bot.
        if store.set_flag(chat_id, "reachable", False):  # counted there, once
            log.info("user %s blocked the bot: nothing is sent to them now", chat_id)
        else:
            log.warning("Telegram refused a message to %s/%s", chat_id, thread_id)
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


async def alert(text: str) -> bool:
    """Operational trouble, to the admins only — never to a user. Whether at
    least one admin got it: a source keeps what it owes them, a loss and its
    hours, until one did (notify.Owed).

    Delivery failures here are swallowed on purpose: an alert that cannot be
    sent must not take down the caller that was already reporting a problem.
    One that reached nobody is logged whole, since nobody read it.

    Only what an admin may yet get is reported as not got, since that is what
    a caller keeps: a text Telegram refuses as written — over 4096
    characters, HTML it cannot parse — would be refused on every try, and,
    kept, would hold every alert owed behind it for good. It goes at once as
    escaped plain text instead (_alert_to); one Telegram takes in no form is
    logged whole and dropped, as got.

    A try that reached nobody is one line in the log, with why for each
    admin, and the alert whole only the first time: a caller that keeps it
    tries again, and an admin who never opened the bot can be out of reach
    for days.
    """
    if cfg.dry_run:
        log.info("[dry-run] alert: %s", text)
        return True
    told = refused = False
    missed: list[str] = []
    for user_id in ADMINS:
        try:
            got = await _alert_to(user_id, text)
        except TelegramAPIError as exc:
            # Out of reach for now — Telegram down, a chat it knows nothing
            # of — and said with the rest, below, without a traceback.
            missed.append(f"{user_id}: {type(exc).__name__}: {exc}")
            continue
        except Exception:
            log.exception("alert to %s failed", user_id)
            missed.append(f"{user_id}: failed")
            continue
        if got is False:
            missed.append(f"{user_id}: blocked the bot")
        told, refused = told or got is True, refused or got is None
    if told or refused:
        _unheard.pop(text, None)
        if not told:
            log.error("Telegram takes this alert in no form, dropped: %s", text)
        return True
    why = "; ".join(missed) or "ADMIN_IDS is empty"
    if text in _unheard:
        _unheard[text] += 1
        log.warning("an alert still reached no admin, try %d (whole in the log at the"
                    " first): %s | %s", _unheard[text], text.split("\n", 1)[0][:200], why)
        return False
    log.error("an alert reached no admin (%s): %s", why, text)
    _unheard[text] = 1
    if len(_unheard) > UNHEARD:
        del _unheard[next(iter(_unheard))]
    return False


# The alerts that reached no admin and are logged whole already, with the
# tries each took: kept by a caller, an alert is tried again, and its text
# once in the log is enough. The oldest are forgotten past UNHEARD, which
# only logs one of them whole once more.
UNHEARD = 100
_unheard: dict[str, int] = {}


# A link in an alert, kept as its words and its address in the plain text an
# alert falls back to: the address of a listing lost is how it is read by hand.
_LINK = re.compile(r'<a\s[^>]*?href="([^"]*)"[^>]*>(.*?)</a>', re.DOTALL)


async def _alert_to(user_id: int, text: str) -> bool | None:
    """`text` to one admin: whether they got it, or None when Telegram takes
    it in no form. Refused as written, it goes again as escaped plain text,
    in as many messages as it takes. An admin Telegram knows no chat of —
    one who never opened the bot — is only out of reach for now: raised,
    as Telegram or the network failing are."""
    try:
        # None: the admin blocked the bot (_send_strict says so).
        return await _send_strict(user_id, 0, text) is not None
    except TelegramBadRequest as exc:
        if outbox.no_chat(exc):
            raise  # out of reach, which alert says
        log.warning("alert to %s refused as written, sent as plain text: %s", user_id, exc)
    plain = html.escape(_flat(_LINK.sub(r"\2 (\1)", text)))
    try:
        for page in _pages(plain.split("\n")):
            if await _send_strict(user_id, 0, page) is None:
                return False
    except TelegramBadRequest as exc:
        log.warning("alert to %s refused as plain text too: %s", user_id, exc)
        return None
    return True


def _card(order_id: int, row: sqlite3.Row, viewer: int, notes: Iterable[str] = ()
          ) -> tuple[str, InlineKeyboardMarkup | None]:
    """The card of a stored order as `viewer` sees it: their own «Отписал»,
    and on an admin's card what only admins see and «Блок». A group's chat
    (a negative id) sees «Беру», or who took the order, instead. `notes`:
    lines /last adds under the tags. In the viewer's language, whoever's tap
    or turn in the outbox draws it."""
    payload, links = json.loads(row["payload"]), json.loads(row["links"])
    with texts.use(store.lang(viewer, viewer)):
        if viewer < 0:
            held = store.taken(viewer, order_id)
            holder = held["name"] if held else None
            text = render(payload, links, row["text"],
                          notes=[*notes, *([texts.taken_line(holder)] if holder else [])])
            return text, _keyboard(order_id, payload, links, group=True, holder=holder)
        admin = viewer in ADMINS
        ban = _ban(payload) if admin else None
        text = render(payload, links, row["text"], admin=admin, ban=ban, notes=notes)
        return text, _keyboard(order_id, payload, links,
                               marked=store.marked(order_id, viewer), admin=admin, ban=ban)


async def deliver(order_id: int, payload: dict, links: list[str]) -> None:
    """The card of a new order, owed to every user it matches
    (_destinations): queued in the outbox, one row each, and sent from there
    at the pace Telegram allows (outbox_loop). Each copy is drawn when its
    turn comes, for its reader: their own «Отписал», an admin's «Блок», and
    every link the order has by then."""
    tier = payload.get("tier", "a")
    readers = _readers(payload)
    people = [reader.id for reader in readers]
    if cfg.dry_run:
        row = store.get_order(order_id)
        text = render(payload, links, row["text"] if row else None)
        log.info("[dry-run] would send order %s (tier %s) to %d user(s):\n%s\n",
                 order_id, tier, len(people), text)
        return
    # A card finished after a restart (pipeline._resume) may be owed or sent
    # to some of these already: outbox_add leaves those as they are.
    queued = _queue(order_id, readers)
    _poke()
    if queued:
        log.info("order %s (tier %s) queued for %d user(s)", order_id, tier, queued)
    elif people:
        log.info("order %s: every user it matches has it or is owed it", order_id)
    elif not store.active_users() and not store.active_groups():
        # Everything upstream worked and the card went nowhere: with nobody
        # set up, silence looks exactly like "no orders today".
        log.warning("order %s (tier %s) reached no user — /start in private and set up",
                    order_id, tier)
        await _nobody_subscribed()
    else:
        # Nobody's settings ask for it: a niche nobody follows, a budget under
        # everyone's minimum — or no niche at all, which goes to nobody.
        log.info("order %s (tier %s) matches no user's settings%s", order_id, tier,
                 "" if match.niches_of(payload) else ": it has no niche")


async def reposted(order_id: int, source: str) -> None:
    """A repost folded into an order (notify.reposted), from `source`. The
    card is not sent again to anyone who has it or is owed it; but from a
    place none of the order's other copies came from, it reaches the users
    who left those places out and keep this one, and theirs it is now —
    queued like any card, and checked again when its turn comes."""
    row = store.get_order(order_id)
    place = _place({"source": source})
    if row is None or not place:
        return
    payload = json.loads(row["payload"])
    came_from = _places_of(payload)
    also = payload.get("also_from")
    others = _places_of(dict(payload, also_from=[s for s in also if s != source]
                             if isinstance(also, list) else []))
    if place in others or place not in came_from:
        return
    read = _host_places()
    readers = [user for user in _readers(payload, came_from)
               if not match.wants(user, payload, others, read)]
    people = [reader.id for reader in readers]
    if not people:
        return
    if cfg.dry_run:
        log.info("[dry-run] would send order %s to %d user(s) its repost from %s reaches",
                 order_id, len(people), source)
        return
    queued = _queue(order_id, readers)
    _poke()
    if queued:
        log.info("order %s: its repost from %s queued for %d user(s) who left out where it"
                 " came from before", order_id, source, queued)


# The sender of the outbox, while outbox_loop runs it.
sender: outbox.Sender | None = None


def _poke() -> None:
    if sender is not None:
        sender.poke()


async def _post(chat_id: int, text: str, markup: InlineKeyboardMarkup | None,
                thread: int = 0) -> int:
    """One message of the outbox's to one chat — into a topic, if `thread`:
    its id, or Telegram's error, raised for the outbox to judge — unlike
    _send, which waits out a flood limit in place and swallows a refusal."""
    msg = await bot.send_message(chat_id, text, link_preview_options=NO_PREVIEW,
                                 reply_markup=markup, message_thread_id=thread or None)
    return msg.message_id


async def _post_to(reader: users.User, text: str, markup: InlineKeyboardMarkup | None
                   ) -> tuple[int, int]:
    """_post to a reader: (the chat it went to, the message's id). A group's
    chat answers for itself — a person's is the outbox's to judge: one made
    a supergroup is moved to its new id and sent there; one the bot was
    removed from or may not write in is marked so, its owner told, and what
    was queued for it dropped (groups.flags)."""
    chat_id = reader.id
    if not reader.group:
        return chat_id, await _post(chat_id, text, markup)
    try:
        if reader.thread:
            return chat_id, await _post(chat_id, text, markup, reader.thread)
        return chat_id, await _post(chat_id, text, markup)
    except TelegramMigrateToChat as exc:
        new = exc.migrate_to_chat_id
        groups.moved(chat_id, new)
        # Sent to the new id as a group's again, so a refusal there is the
        # group's to answer for too.
        moved = store.reader(new)
        if moved is not None and moved.group and moved.id == new:
            return await _post_to(moved, text, markup)
        return new, await _post(new, text, markup)
    except TelegramForbiddenError:
        groups.flags(chat_id, False, False)
        raise outbox.Skip("the bot is no longer in the group") from None
    except TelegramBadRequest as exc:
        why = str(exc).lower()
        if reader.thread and "thread not found" in why:
            # The feed's topic was deleted, or the chat has no topics now:
            # General from here on.
            store.group_thread(chat_id, None, None)
            log.info("group %s: its topic %s is gone, the feed goes to General",
                     reader.group, reader.thread)
            return await _post_to(dataclasses.replace(reader, thread=0), text, markup)
        if "chat not found" in why:
            groups.flags(chat_id, False, False)
        elif any(word in why for word in _MUTED):
            groups.flags(chat_id, True, False)
        else:
            raise
        raise outbox.Skip("the group cannot be written to") from None


# What Telegram says when the bot is in a group and may not write there: no
# right to send messages, or a forum whose general topic is closed.
_MUTED = ("rights", "not enough", "chat_write_forbidden", "topic_closed")


async def _send_row(row: sqlite3.Row) -> None:
    """Send one row of the outbox (outbox.Sender's `send`). A card is drawn
    now, for its reader, and written down as delivered — counted in their
    own numbers and taken off the queue — in one transaction."""
    chat_id = row["chat_id"]
    if chat_id < 0:
        # A group made a supergroup since the row was read moved it with
        # itself: sent where it is owed now, not skipped as nobody's.
        chat_id = store.outbox_chat(row["id"]) or chat_id
    if row["order_id"] is None:
        # Queued while they took it; stopped, banned or found to have blocked
        # the bot since — or, for the line over the first cards, paused.
        reader = store.reader(chat_id)
        if reader is None or not (reader.gets_cards if row["batch"].startswith("sample:")
                                  else reader.takes_messages):
            raise outbox.Skip("no longer takes it")
        if row["batch"] == store.INVITE and reader.set_up:
            # An invitation to set up, to someone who came back and did.
            raise outbox.Skip("set up since")
        body = json.loads(row["body"] or "{}")
        if cfg.dry_run:
            log.info("[dry-run] would send %s to %s:\n%s\n", row["batch"], chat_id, body.get("text"))
            return
        buttons = body.get("markup")
        await _post_to(reader, str(body.get("text") or ""),
                       InlineKeyboardMarkup.model_validate(buttons) if buttons else None)
        return
    order_id = row["order_id"]
    order = store.get_order(order_id)
    if order is None:
        raise outbox.Skip("the order is gone")
    # Queued while they got cards; paused, stopped or banned since — or, a
    # group, its Team ended or the bot removed from it.
    reader = store.reader(chat_id)
    if reader is None or not reader.gets_cards:
        raise outbox.Skip("no longer gets cards")
    if store.delivered(order_id, chat_id):
        store.outbox_done(row["id"])
        return
    payload = json.loads(order["payload"])
    # Its author blocked since it was queued — an admin's «Блок» on a scam
    # the moment its card landed — it goes to nobody, however long it waited.
    if _ban(payload) is not None:
        raise outbox.Skip("its author is blocked")
    # Queued under the settings they had then; narrowed since — a niche or a
    # section dropped, the budget raised, a country or a place left out — it
    # is no longer theirs, however long it waited.
    if not match.wants(reader, payload, _places_of(payload), _host_places()):
        raise outbox.Skip("no longer matches their settings")
    text, markup = _card(order_id, order, chat_id)
    if cfg.dry_run:
        log.info("[dry-run] would send order %s to %s:\n%s\n", order_id, chat_id, text)
        return
    chat_id, message_id = await _post_to(reader, text, markup)
    kinds = match.counted(reader.wanted, payload, "cards", _place(payload))
    # A plan that holds cards back on purpose is no slowness of the feed's.
    also = [] if reader.allows.delay else _lag(row, payload)
    # Telegram has it now: a database that refuses to write it down has the
    # outbox try the write again, never the card.
    outbox.written(lambda: store.record_delivery(order_id, chat_id, 0, message_id, kinds,
                                                 outbox_id=row["id"], also=also))


def _lag(row: sqlite3.Row, payload: dict) -> list[str]:
    """What a card just sent counts as for the speed of the feed: how long
    it took from its post to this reader (store.lag_kind), under the place it
    came from. Nothing for the first cards after setup, which are a day old
    on purpose, or for a post that says no time a card could be late by."""
    posted = payload.get("posted_at")
    if str(row["batch"] or "").startswith("sample:") or isinstance(posted, bool) \
            or not isinstance(posted, int | float) or not 0 < posted < time.time() + 86400:
        return []
    return [store.lag_kind(_place(payload), max(0.0, time.time() - posted))]


# What the bot owes the admins, oldest first: the outbox's alerts and the
# day's «Карточкам некуда идти». Each is told once and never again — a card
# given up on, the database refusing writes — so one that reached nobody is
# the loss told to nobody: kept and tried again until an admin got it, by
# the keeper itself (alone), since there may never be a next loss to bring
# it along, at the sources' pace (notify.AGAIN). In memory, as the sources
# keep theirs: a restart forgets them, and alert() logged each whole. Sent
# by this module's alert, looked up at each try.
_owed = notify.Owed(alone=True, send=lambda text: alert(text))


async def _lost(row: sqlite3.Row, why: str) -> None:
    """The first message of an order or a batch the outbox gave up on, said
    to the admins — the outbox tells it once, restart or not, since a card
    that cannot be sent fails for everyone alike; kept until an admin got it
    (_owed). A broadcast's are in its report instead."""
    order_id = row["order_id"]
    if order_id is not None:
        what = f"Карточка заказа #{order_id} не дошла до пользователя {row['chat_id']}"
    elif row["batch"].startswith(store.BROADCAST):
        return
    else:
        what = f"Сообщение ({html.escape(row['batch'])}) не дошло до {row['chat_id']}"
    await _owed.tell(f"⚠️ <b>Не доставлено</b>\n{what}: <code>{html.escape(why[:200])}</code>\n"
                     "Счёт за день - в /status, по источникам - в /stats.")


# Broadcasts whose report is being sent right now. Rows settle side by side,
# and two of them must not both find a broadcast drained and report it twice.
_reporting: set[int] = set()
# A report that could not be sent is tried again this many seconds later —
# not by every row that settles meanwhile, which during an outage of
# Telegram's is twenty-five a second — or by the next start.
REPORT_AGAIN = 60.0
_report_wait = 0.0
_report_retry: asyncio.Task | None = None


async def _settled(row: sqlite3.Row | None = None) -> None:
    """A row left the outbox — sent, skipped or given up on: each broadcast
    with nothing left to send is reported to whoever sent it, and is done
    once the report went. A report the network or Telegram failed is tried
    again; nothing here raises, so the outbox goes on either way."""
    global _report_wait, _report_retry
    if time.time() < _report_wait:
        return
    for done in store.broadcasts_drained():
        if done["id"] in _reporting:
            continue
        _reporting.add(done["id"])
        try:
            await _send(done["by"], 0, texts.broadcast_report(done))
        except Exception as exc:
            log.warning("broadcast %s: the report could not be sent, again in %ss: %s",
                        done["id"], REPORT_AGAIN, f"{type(exc).__name__}: {exc}"[:300])
            _report_wait = time.time() + REPORT_AGAIN
            if _report_retry is None or _report_retry.done():
                _report_retry = asyncio.create_task(_settle_later())
            return
        finally:
            _reporting.discard(done["id"])
        if store.broadcast_reported(done["id"]):
            log.info("broadcast %s done: %s sent, %s skipped, %s lost of %s", done["id"],
                     done["sent"], done["skipped"], done["lost"], done["queued"])


async def _settle_later() -> None:
    await asyncio.sleep(REPORT_AGAIN)
    await _settled()


async def _stuck(why: str) -> None:
    """The database refused to write down a message Telegram took
    (outbox.Sender's `stuck`): said to the admins once each time it starts,
    since nothing is sent until it passes, and kept until an admin got it
    (_owed)."""
    await _owed.tell("⚠️ <b>База не принимает запись</b>\n"
                     f"Telegram принял сообщение, а записать это не удалось: "
                     f"<code>{html.escape(why[:200])}</code>\n"
                     "Отправка стоит и пойдёт сама, когда база снова примет запись; принятое "
                     "Telegram повторно не уйдёт. Проверь место на диске: перезапуск до этого "
                     "отправит принятое ещё раз.")


def make_sender(clock: outbox.Clock | None = None, rate: float | None = None) -> outbox.Sender:
    """The sender of the outbox with what the bot hangs on it: each row drawn
    when its turn comes, a loss told, a broadcast reported, a database that
    refuses writes told."""
    return outbox.Sender(_send_row, rate=rate or send_rate(), clock=clock,
                         lost=_lost, settled=_settled, stuck=_stuck)


async def outbox_loop() -> None:
    """The outbox, sent for as long as the bot runs; restarted after a crash,
    since nothing reaches a user without it."""
    global sender
    sender = make_sender()
    log.info("outbox: %d message(s) waiting, sent at %g a second",
             store.outbox_waiting(), sender.rate)
    while True:
        try:
            # A broadcast whose last row went just before a restart is still
            # owed its report.
            await _settled()
            await sender.run()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("outbox: the sender crashed, starting it again")
            await asyncio.sleep(5)
            # What Telegram took and the database has not written down yet
            # is not to be sent again by the new one either.
            unwritten = sender.unwritten
            sender = make_sender()
            sender.unwritten.update(unwritten)


async def _sample(user: users.User) -> None:
    """What a user who has just set up sees first (account.after_setup): the
    newest SAMPLE_SIZE posts of the last SAMPLE_HOURS that match them, oldest
    first, under one message that says how many there were in all and what
    a card's buttons are for — or one saying there were none, with how many
    their own filters hid and the way to the settings. Through the outbox,
    like any card: one batch of their own, so it takes turns with the orders
    coming in, the message first. A post they have or are owed already is
    left out."""
    since = time.time() - texts.SAMPLE_HOURS * 3600
    fits, hidden = [], 0
    for row in store.orders_since(since):
        payload = json.loads(row["payload"])
        if not match.deliverable(payload):
            continue
        reason = match.why_not_user(user, payload, _places_of(payload), _host_places())
        if reason in match.FILTERS:
            hidden += 1
        elif reason is None and not store.owed(row["id"], user.id):
            fits.append(row["id"])
    chosen = fits[-texts.SAMPLE_SIZE:]
    if cfg.dry_run:
        log.info("[dry-run] would send %s after setup: %s", user.id, chosen or "nothing")
        return
    batch = f"sample:{user.id}"
    if chosen:
        body: dict = {"text": texts.sample_head(len(chosen), len(fits))}
    else:
        body = {"text": texts.sample_none(hidden)}
        if buttons := account.shortcuts(user):
            body["markup"] = buttons.model_dump(mode="json", exclude_none=True)
    store.outbox_add([user.id], batch=batch, body=body)
    for order_id in chosen:
        store.outbox_add([user.id], batch=batch, order_id=order_id)
    _poke()
    log.info("user %s set up: %d post(s) of the last day queued", user.id, len(chosen))


account.after_setup = _sample
account.support_team = support_team
billing.poke = _poke
billing.api = bot
groups.poke = _poke
account.places_of = _places_of
account.places = lambda: _places(source_reads())


# The day the admins were last told cards have nowhere to go. In memory: a
# restart may say it once more that day, which is cheaper than a column.
_unsent_told: str | None = None


async def _nobody_subscribed() -> None:
    """A card that reached nobody, said to the admins once a day: the log
    alone is nobody's, and every card after this one goes nowhere too. One
    that reached no admin is kept and tried again on its own (_owed), not by
    the next card: with Telegram down every card would wait out the network
    for each admin, and with an admin who never opened the bot every card
    would cost a refused request."""
    global _unsent_told
    if _unsent_told == (today := store.day()):
        return
    # Set before the send, so a card delivered meanwhile does not say it too.
    _unsent_told = today
    await _owed.tell(
        "⚠️ <b>Карточкам некуда идти</b>\nНи у кого нет включённой ленты: заказы и "
        "вакансии сохраняются, но никуда не уходят.\n\nНастрой свою: /start в личке."
    )


async def _redraw(order_id: int, chat_id: int, message_id: int, viewer: int) -> None:
    """Draw one copy of a card again, as `viewer` sees it now: their own mark
    taken or set, its author blocked or let back. One copy, never every one:
    a card is personal, and a mark changes nobody else's. A copy Telegram will
    not let the bot edit any more — too old, deleted — is left as it is."""
    row = store.get_order(order_id)
    if row is None:
        return
    text, markup = _card(order_id, row, viewer)
    if cfg.dry_run:
        log.info("[dry-run] would redraw order %s in %s:\n%s\n", order_id, chat_id, text)
        return
    for _ in range(2):
        try:
            await bot.edit_message_text(text, chat_id=chat_id, message_id=message_id,
                                        link_preview_options=NO_PREVIEW, reply_markup=markup)
        except TelegramRetryAfter as exc:
            await asyncio.sleep(exc.retry_after + 1)
            continue
        except (TelegramBadRequest, TelegramForbiddenError):
            log.debug("edit skipped for order %s in %s", order_id, chat_id)
        break
    else:
        # Throttled twice: the copy shows what it showed, and the next tap
        # draws it right.
        log.warning("order %s in %s: not redrawn, Telegram kept throttling", order_id, chat_id)


# --- daily recap -------------------------------------------------------------

async def _sleep_until_recap() -> None:
    now = datetime.now(config.tz())
    target = now.replace(hour=cfg.recap_hour, minute=0, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    # Never zero: waking a hair early would otherwise spin until the second ticks.
    await asyncio.sleep(max(1.0, (target - now).total_seconds()))


async def send_recap(recap_day: str) -> list[int]:
    """One day's report — the users and their cards, the totals, a message
    per platform — to the admins and nobody else: a user's own numbers are
    /me's. Straight to each admin, not through the outbox: they are a handful,
    and four messages a day each is nothing to Telegram's limits. Whom it
    reached."""
    data = store.stats_between(recap_day, recap_day)
    reports = render_stats(
        f"Итоги за {_day(recap_day)}", data, source_titles(),
        store.order_payloads(recap_day, recap_day), store.platform_stats(recap_day, recap_day),
        models=store.llm_stats(recap_day, recap_day),
        product=product_numbers(recap_day, recap_day, data),
    )
    if cfg.dry_run:
        log.info("[dry-run] would send recap:\n%s\n",
                 "\n\n".join(_plain(blocks) for blocks in reports))
        return []
    readers = sorted(ADMINS)
    for admin in readers:
        for blocks in reports:
            await _send_rich(admin, 0, blocks)
    # Once a day, so it costs nothing to say — and a recap that reached
    # nobody is otherwise a morning of silence with no cause.
    log.info("recap for %s sent to %d admin(s)", recap_day, len(readers))
    return readers


async def recap_loop() -> None:
    """Yesterday's numbers, once a morning, to the admins."""
    while True:
        await _sleep_until_recap()
        try:
            yesterday = store.day(-1)
            # A restart inside the recap hour must not send it twice.
            if store.claim_recap(yesterday):
                await send_recap(yesterday)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("recap failed")


# --- commands ----------------------------------------------------------------

# Answer a tap that has already changed something, and survive an answer
# Telegram refuses as too late.
_answer = account.answer_tap


@dp.callback_query(F.data.startswith(PITCH))
async def cb_pitch(q: CallbackQuery) -> None:
    """«Отписал»: whoever tapped it wrote to this client.

    A mark of their own (store.mark): only their card changes, nobody else's,
    and nobody is shown who else wrote. Counted under the feed the order came
    from and in the user's own numbers. The button then takes the mark back,
    because a thumb slips; it carries what it offers, so a tap on a copy drawn
    before the last change changes nothing and redraws that copy.
    """
    if q.message and q.message.chat.id < 0 and store.group_at(q.message.chat.id) is not None:
        # A group's card has «Беру», never «Отписал»: a mark drawn on it would
        # turn the card everyone reads into one person's.
        await q.answer(texts.STALE, show_alert=True)
        return
    ref = _INTENT_REF.fullmatch(q.data.removeprefix(PITCH))
    row = store.get_order(int(ref[1])) if ref else None
    if row is None:
        await q.answer(texts.order_gone(ORDER_DAYS), show_alert=True)
        return
    order_id, wanted, who = int(ref[1]), ref[2] == "1", q.from_user.id
    # The card tapped is this order's own in this chat, as with «Беру»: a
    # button that names another order would redraw the message as that one,
    # and order ids are counted up one by one, so a client that sends data no
    # button carries would read every order there is, free. An admin's DM is
    # let through: /last draws cards there with no delivery row, and an admin
    # may read every order anyway.
    chat, message_id = (q.message.chat.id, q.message.message_id) if q.message else (0, 0)
    if not (who in ADMINS and chat == who) and not any(
            d["chat_id"] == chat and d["message_id"] == message_id
            for d in store.list_deliveries(order_id)):
        await q.answer(texts.STALE, show_alert=True)
        return
    reader = store.user(who)
    payload = json.loads(row["payload"])
    kinds = match.counted(reader.wanted if reader else users.Settings(), payload, "pitched",
                          _place(payload))
    changed = store.mark(order_id, who, wanted, kinds)
    if changed:
        answer = texts.PITCH_ON if wanted else texts.PITCH_OFF
    else:
        answer = texts.PITCH_ALREADY_ON if wanted else texts.PITCH_ALREADY_OFF
    await _answer(q, answer)
    if q.message:
        try:
            await _redraw(order_id, q.message.chat.id, q.message.message_id, who)
        except Exception:
            # The mark and its count are stored: a card left as it was is the
            # whole cost, and the next tap or /last draws it right.
            log.exception("order %s: the tapped card could not be redrawn", order_id)


@dp.callback_query(F.data.startswith(TAKE))
async def cb_take(q: CallbackQuery) -> None:
    """«Беру» on a group's card: whoever taps it first takes the order.

    One row per card and group (store.take), so of two taps at once the
    first wins and the second is told who has it. The card, which everyone
    in the group sees, then says who took it, and its button lets it go —
    for the one who took it alone. It carries what it offers, as «Отписал»
    does: a tap on a copy drawn before the last change redraws it.
    """
    ref = _INTENT_REF.fullmatch((q.data or "").removeprefix(TAKE))
    chat = q.message.chat.id if q.message else 0
    if chat >= 0 or store.group_at(chat) is None:
        # A group's button in a DM, or in a chat that has no feed.
        await q.answer(texts.TAKE_DM if chat > 0 else texts.STALE, show_alert=True)
        return
    if ref is None or store.get_order(int(ref[1])) is None:
        await q.answer(texts.order_gone(ORDER_DAYS, texts.TAKE_GONE), show_alert=True)
        return
    order_id, wanted, who = int(ref[1]), ref[2] == "1", q.from_user
    # The card tapped is this order's own in this group: a button that names
    # another order would redraw the message as that one.
    if not any(d["chat_id"] == chat and d["message_id"] == q.message.message_id
               for d in store.list_deliveries(order_id)):
        await q.answer(texts.STALE, show_alert=True)
        return
    changed, holder = store.take(chat, order_id, who.id,
                                 who.full_name or who.username or str(who.id), wanted)
    if changed:
        answer = texts.TAKE_ON if wanted else texts.TAKE_OFF
    elif holder is None:
        answer = texts.TAKE_FREE
    elif holder["user_id"] == who.id:
        answer = texts.TAKE_MINE
    else:
        answer = texts.take_held(holder["name"])
    await _answer(q, answer, alert=holder is not None and holder["user_id"] != who.id)
    try:
        await _redraw(order_id, chat, q.message.message_id, chat)
    except Exception:
        # Who took it is stored: a card left as it was is the whole cost,
        # and the next tap draws it right.
        log.exception("order %s: the tapped group card could not be redrawn", order_id)


async def _redraw_admins(order_id: int) -> None:
    """The copies of a card in the admins' own chats, drawn again: the ones
    that show a block. Users' copies say nothing of blocks."""
    for d in store.list_deliveries(order_id):
        if d["chat_id"] in ADMINS:
            await _redraw(order_id, d["chat_id"], d["message_id"], d["chat_id"])


async def _redraw_author(author: str, first: int | None = None) -> None:
    """The admins' copies of every card of `author` still on disk, after a
    block or its lifting, so the whole run of a bot's cards says so — `first`,
    the order tapped, before the rest. The block is stored by now: a card left
    as it was is the whole cost of a failure here."""
    try:
        ids = store.orders_by(author)
    except Exception:
        log.exception("the cards of %s could not be found to redraw", author)
        ids = []
    if first is not None:
        ids = [first] + [i for i in ids if i != first]
    for order_id in ids:
        try:
            await _redraw_admins(order_id)
        except Exception:
            log.exception("order %s: cards could not be redrawn with the block", order_id)


@dp.callback_query(F.data.startswith(BAN))
async def cb_ban(q: CallbackQuery) -> None:
    """«Блок»: the author of this order is a bot, or as good as one.

    From then on their posts stop at the door, on every feed of the platform
    (pipeline.sink), and every admin's card of theirs still on disk says who
    blocked them. Admins only, and only on an admin's card: a block quietly
    costs everyone whatever that author posts next, and anyone at all can
    /start the bot. The button then lifts the block, because a thumb slips;
    like «Отписал», it carries what it offers, so a tap on a copy drawn before
    the last change changes nothing and brings that copy up to date.
    """
    ref = _INTENT_REF.fullmatch(q.data.removeprefix(BAN))
    row = store.get_order(int(ref[1])) if ref else None
    if row is None:
        await q.answer(texts.order_gone(ORDER_DAYS, texts.BAN_GONE), show_alert=True)
        return
    order_id, wanted, who = int(ref[1]), ref[2] == "1", q.from_user
    payload = json.loads(row["payload"])
    if (author := _author(payload)) is None:
        await q.answer("Автор этого заказа неизвестен - блокировать некого.", show_alert=True)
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
                  "Если по ошибке - «Разблокировать».")
    elif not wanted and ban is not None:
        changed = store.block(key, None)
        answer = f"Блок с {shown} снят: посты снова читаются."
    elif ban is None:
        changed, answer = False, "Автор уже не в блоке - карточка обновлена."
    else:
        changed, answer = False, "Автор уже в блоке - карточка обновлена."
    if changed:
        log.info("%s %s by %s from order %s", "blocked" if wanted else "unblocked",
                 key, who.id, order_id)
    await _answer(q, answer)
    if q.message:
        try:
            await _redraw(order_id, q.message.chat.id, q.message.message_id, who.id)
        except Exception:
            log.exception("order %s: the tapped card could not be redrawn", order_id)
    if changed:
        await _redraw_author(key, order_id)


# Last of all, after the cards' buttons above and the settings screens'
# (account.router): its own router, since a handler on the dispatcher itself
# would be tried before any router's.
_leftovers = Router(name="leftovers")


@_leftovers.callback_query()
async def cb_stale(q: CallbackQuery) -> None:
    """A button no handler takes: one an older version drew on cards that are
    still in the chats. Answered, so the tap does not spin until Telegram gives
    up on it; the next redraw of the card takes it away."""
    await _answer(q, texts.STALE)


# Anything else written in a DM — free text, a mistyped command — gets told
# where things are instead of silence. In a group the bot is not the one
# spoken to, so it stays quiet there.
_leftovers.message.register(account.unknown, F.chat.type == ChatType.PRIVATE)

dp.include_routers(billing.router, groups.router, account.router, _leftovers)

# The users' commands: the settings and the feed (account.py), and /help.
PUBLIC_COMMANDS = texts.COMMANDS
ADMIN_COMMANDS = (
    ("status", "живы ли источники и модели"),
    ("list", "[telegram | reddit | hn | boards | mail] - источники и подписки"),
    ("stats", "[дней | telegram | reddit | hn | boards | mail | ключ | дни | когорты] - что разобрано"),
    ("llm", "[дней] - модели: кто отвечает, кто на паузе, сколько ушло в резерв"),
    ("logs", "[сервис] - последние строки лога"),
    ("mail", "[n] - последние письма с форумов"),
    ("last", "[n] - перерисовать последние заказы"),
    ("add", "@chat | r/sub … - добавить источники, можно списком"),
    ("remove", "@chat | id | r/sub - убрать источник"),
    ("geo", "[источник страна | источник -] - страна источника для постов, где её нет"),
    ("off", "telegram | reddit | hn | boards | mail - перестать читать платформу, без деплоя"),
    ("on", "telegram | reddit | hn | boards | mail - снова читать выключенную"),
    ("block", "ключ | id | @юзернейм … - заблокировать автора без карточки, можно списком"),
    ("blocked", "заблокированные авторы"),
    ("unblock", "ключ | имя - разблокировать автора"),
    ("users", "[тихие | топ | все] - пользователи: сколько, новые, активные, кто что выбрал"),
    ("user", "id | @username - настройки, план и карточки пользователя"),
    ("ban", "id | @username - закрыть пользователю доступ к боту"),
    ("unban", "id | @username - вернуть доступ"),
    ("forget", "id | @username - стереть данные человека по его просьбе"),
    ("plan", "id | @username | -chat id [план [дней]] - тариф: free, plus, pro; группе - team"),
    ("invoice", "номер - счёт по номеру: кто, за что, статус, заказ в Heleket или Stars"),
    ("refund", "номер - вернуть звёзды, которыми оплачен счёт в Telegram Stars"),
    ("promo", "[код процент людей ДД.ММ.ГГГГ ЧЧ:ММ | код стоп] - промокоды на скидку"),
    ("broadcast", "текст - рассылка всем пользователям, сначала предпросмотр"),
)


def help_text(admin: bool) -> str:
    """/help: what the bot does, its sections, the buttons on a card and the
    commands (texts.help_html), then, for an admin, theirs. Rich HTML: as
    eight paragraphs of plain text it was the one message nobody read."""
    out = texts.help_html([_usage(c) for c in texts.COMMANDS], support_team())
    if admin:
        out += "".join([
            "<h4>Для админов</h4>",
            _ul([
                ("<b>🚫 Блок</b> на карточке - автор заказа бот или спамер: его посты "
                 "больше не читаются ни в одном чате платформы, а его карточки получат "
                 "отметку. Бота без карточек - /block, снять - «Разблокировать» на "
                 "карточке или /unblock"),
                ("<b>📨 Отписал</b> у каждого свой и видно только ему; /stats считает "
                 "отметки по источникам - откуда заказы берут в работу"),
                (f"Итоги за прошлые сутки приходят каждый день в {cfg.recap_hour}:00 - "
                 "только админам; пользователи видят свои цифры в /me"),
            ]),
            "<h4>Админ-команды</h4>",
            _ul(map(_usage, ADMIN_COMMANDS)),
        ])
    return out


def _usage(command: tuple[str, str]) -> str:
    """`/list [telegram | reddit] — источники`: the arguments next to the
    command, where they are typed. The menu's text carries them in front of
    the description, after a dash, which in /help read as two descriptions."""
    name, about = command
    args, sep, what = about.partition(" - ")
    return html.escape(f"/{name} {args} - {what}" if sep else f"/{name} - {about}")


@dp.startup()
async def _publish_commands() -> None:
    """Fill Telegram's own command menu.

    Without this there is no hint when you type `/` and no menu button, so the
    only way to learn a command was to be told it. Admins get their own list per
    chat scope — a group-wide admin list would advertise them to everyone there.

    Whoever has no menu of their own yet (_menu_of) and everyone in a group is
    shown the one for the language their Telegram is in: Russian for those
    account.speaks takes to read it, English, the one for no language, for the
    rest.
    """
    try:
        for lang, codes in (("en", (None,)), ("ru", account.READ_RUSSIAN)):
            with texts.use(lang):
                menus = [(texts.COMMANDS, BotCommandScopeAllPrivateChats()),
                         (texts.GROUP_COMMANDS, BotCommandScopeAllGroupChats())]
            for code in codes:
                for commands, scope in menus:
                    await bot.set_my_commands(
                        [BotCommand(command=n, description=d) for n, d in commands],
                        scope=scope, language_code=code)
    except TelegramAPIError:
        # A menu is not worth failing startup over.
        log.warning("could not publish the command menu", exc_info=True)
    for user_id in ADMINS:
        # In the admin's own language, the admins' commands after the users'.
        await _menu_of(user_id)


async def _menu_of(user_id: int) -> None:
    """One chat's own command menu: the users' commands in its user's
    language, and for an admin theirs after them. The menu of every private
    chat goes by the language of a user's Telegram, which need not be the one
    they picked here.

    ponytail: a chat's menu is published when its user picks a language or
    sends /start, never to every user at startup; a command added later
    reaches those menus then. Publish to every user at startup if that proves
    too late."""
    lang, admin = store.lang(user_id), user_id in ADMINS
    scope = BotCommandScopeChat(chat_id=user_id)
    try:
        with texts.use(lang):
            commands = [*texts.COMMANDS, *(ADMIN_COMMANDS if admin else ())]
        await bot.set_my_commands(
            [BotCommand(command=n, description=d) for n, d in commands], scope=scope)
    except TelegramAPIError:
        # An admin who has never written to the bot has no chat to scope to,
        # and a menu is worth no failure: one must not cost the others theirs.
        log.warning("no command menu for %s", user_id)


account.menu = _menu_of


# Seconds between two tries at the bot's own name, while Telegram cannot say.
NAME_AGAIN = 30.0
# The task asking it, held so it is not collected mid-wait.
_naming: set[asyncio.Task] = set()


async def _ask_name() -> None:
    """Ask until Telegram answers: without the name a paid group has no link
    to add the bot by, and the screens leave the button out."""
    while True:
        try:
            account.bot_name = (await bot.get_me()).username or ""
            return
        except TelegramAPIError as exc:
            log.warning("the bot's username is not known yet, no link adds it to a group: %s",
                        exc)
            await asyncio.sleep(NAME_AGAIN)


@dp.startup()
async def _learn_name() -> None:
    """The bot's @username, which the links that add it to a group and open
    a group's settings in the DM are made of (account.bot_name) — asked in
    the background, so a slow answer holds nothing else up."""
    task = asyncio.create_task(_ask_name())
    _naming.add(task)
    task.add_done_callback(_naming.discard)


@dp.startup()
async def _invite_old_subscribers() -> None:
    """The invitation to the old feed's subscribers, queued once in the
    outbox (account.invite_old_subscribers), which sends it at its pace."""
    if account.invite_old_subscribers():
        _poke()


@dp.message(Command("help"))
async def cmd_help(m: Message) -> None:
    """Deliberately not private-only: in a group this is the only справка there is.
    The admins' part is shown in an admin's DM alone: an admin is often in a
    customer's Team group, and what /help says there the whole group reads."""
    await _answer_rich(m, help_text(is_admin(m) and m.chat.type == ChatType.PRIVATE))


# Between two sources of one /add: about the pace of typing them by hand. A
# dozen username lookups or joins within a second is the burst Telegram floods
# and bans for; a subreddit's check is one call to Monid.
ADD_GAP = 5.0
# How many times one reference is tried while its source answers "not now"
# (registry.Later), and the pause before the n-th retry is n times the gap.
# Retried right away rather than after the rest of the list: what a subreddit
# is checked through answers a busy moment with an error that is gone in
# seconds. A wait the source named replaces the pause when it is the longer one.
ADD_TRIES = 3
ADD_RETRY_GAP = 30.0
# References per message of a long /add's report. A list of a hundred
# references takes minutes, and a deploy in the middle of it would otherwise
# take the whole report with it.
ADD_REPORT_EVERY = 10
# A single /add that has not answered in this many seconds says it is still at
# it: a check that was told "not now" waits half a minute before it asks again.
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
            await m.answer("Пока не вышло - повторю сам, ответ придёт в течение нескольких минут.")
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
            "/add @channel - Telegram: юзернейм, t.me-ссылка или приватный инвайт t.me/+hash\n"
            "/add r/forhire - сабреддит\n"
            "/add @a @b r/c - несколько сразу: через пробел, запятую или с новой строки\n\n"
            "Почтовые форумы командами не добавляются: как читать их письма, описано "
            "в коде, а ящик - в .env на сервере.\n"
            "Треды Hacker News тоже: они находятся сами каждый месяц, а какие читать - "
            "HN_THREADS в .env."
        )
        return
    if len(refs) == 1:
        note = asyncio.create_task(_say_later(
            m, ADD_NOTE_AFTER,
            "Проверяю, ответ придёт в течение пары минут.",
        ))
        try:
            reply = await _add_patiently(refs[0], ADD_TRIES, m)
        finally:
            note.cancel()
        await m.answer(reply)
        return
    await m.answer(
        f"Добавляю {len(refs)} по одному, итог - частями по {ADD_REPORT_EVERY}. "
        "На каждый уходит от нескольких секунд до минуты. "
        "Что не проверилось сразу (источник не отвечает, читатель переподключается), "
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
        await m.answer("Использование: /remove @channel или r/sub - или id источника из /list")
        return
    await m.answer(await drop_source(command.args.strip()))


GEO_USAGE = ("Использование: /geo r/sub IN - страна источника для его постов, где страна "
             "не названа; /geo r/sub - - без страны; /geo r/sub auto - определять по его "
             "постам, как у всех; /geo - у каких источников есть. "
             "Источник - как в /list: r/sub, ключ (reddit:sub, telegram:-100…) или название чата.")


def _feeds_named(ref: str) -> list[str]:
    """The feeds an admin's reference names, as /list shows them: the key
    (`reddit:forhire`, `telegram:-100…`), the title (`r/forhire`, a chat's
    name), a subreddit as /add takes it or a chat's id; a feed /geo set a
    country for and that was removed since, by its key. Any case."""
    titles = source_titles()
    low = " ".join(ref.split()).lower()
    # A subreddit as /add takes it: "/r/x/" and the link to it as well; a
    # chat's name that only looks like a link is left as it is.
    bare = low
    for prefix in ("https://", "http://", "www.", "old.", "new.", "reddit.com/"):
        bare = bare.removeprefix(prefix)
    if (bare := bare.strip("/")).startswith("r/"):
        low = bare
    if low.startswith("r/"):
        keys = {f"reddit:{low[2:]}"}
    elif re.fullmatch(r"-?\d+", low):
        keys = {f"telegram:{low}"}
    else:
        keys = {low}
    known = set(titles) | set(store.feed_countries())
    return sorted(k for k in known
                  if k.lower() in keys or " ".join((titles.get(k) or "").split()).lower() == low)


def _geo_list() -> str:
    """Every feed with a country, /geo's or its posts', as a rich message."""
    titles = source_titles()
    rows = {src: row for src, row in store.feed_countries().items()
            if src in titles or row["by"] is not None}
    if not rows:
        return ("<p>Ни у одного источника страны нет: страна поста - только та, что "
                f"названа в нём самом.</p><footer>{html.escape(GEO_USAGE)}</footer>")
    out = [f"<h3>🌐 Страна источника ({len(rows)})</h3>", _ul(
        f"<b>{html.escape(titles.get(src) or src)}</b> - "
        + (html.escape(row["country"]) or "без страны")
        + ("" if src in titles else " · источник удалён")
        + f" · {html.escape(row['by_name'] or str(row['by'] or 'по его постам'))}"
        + (f", {at}" if (at := _moment(row["at"])) else "")
        + f"<br><code>{html.escape(src)}</code>"
        for src, row in rows.items())]
    out.append("<footer>Пост из такого источника, где страна не названа, считается из этой "
               "страны - и не придёт тем, кто её исключил. Снять: /geo &lt;источник&gt; -, "
               "определять по постам: /geo &lt;источник&gt; auto</footer>")
    return "".join(out)


@dp.message(Command("geo"))
async def cmd_geo(m: Message, command: CommandObject) -> None:
    """/geo: the country of a feed whose posts name none, for the
    countries' filter (store.feed_countries, pipeline._handle). Only for the
    posts read from now on: a card already sent stays as it went."""
    if not await _admin_only(m):
        return
    text = " ".join((command.args or "").split())
    if not text:
        await _answer_rich(m, _geo_list())
        return
    ref, _, code = text.rpartition(" ")
    if not ref:
        await m.answer(GEO_USAGE)
        return
    feeds = _feeds_named(ref)
    if not feeds:
        await m.answer(f"Нет источника «{html.escape(ref)}». Источники и их ключи - в /list.")
        return
    if len(feeds) > 1:
        await m.answer(f"«{html.escape(ref)}» - это несколько источников: "
                       f"{', '.join(html.escape(f) for f in feeds)}. Укажи ключ.")
        return
    source = feeds[0]
    label = html.escape(source_titles().get(source) or source)
    who = m.from_user
    if code == "-":
        if store.set_feed_country(source, "", who.id, who.full_name[:64]):
            await m.answer(f"🌐 {label}: страна снята. Страна его постов - только та, "
                           "что названа в них самих.")
        else:
            await m.answer(f"У {label} страна и так снята.")
        return
    if code.lower() == "auto":
        store.set_feed_country(source, None)
        country = await pipeline.learn_country(source)
        await m.answer(f"🌐 {label}: страна определяется по его постам. Сейчас - "
                       f"{country or 'не понять'}.")
        return
    country = facts.country_code(code) if len(code) <= 32 else None
    if country is None or not facts.is_country(country):
        await m.answer(f"«{html.escape(code)}» - не страна. Нужен код из двух латинских букв: "
                       "IN, US, RU…")
        return
    if not store.set_feed_country(source, country, who.id, who.full_name[:64]):
        await m.answer(f"У {label} страна и так {country}.")
        return
    await m.answer(f"🌐 {label} - {country}. Его новые посты, где страна не названа, "
                   f"считаются из {country}: их не получат те, кто исключил эту страну. "
                   "Уже отправленные карточки не меняются.")


@dp.message(Command("off"))
async def cmd_off(m: Message, command: CommandObject) -> None:
    await _switch(m, command, on=False)


@dp.message(Command("on"))
async def cmd_on(m: Message, command: CommandObject) -> None:
    await _switch(m, command, on=True)


def _platform_label(name: str) -> str:
    """«👽 Reddit»: a platform as /list heads it."""
    icon, title = PLATFORM_ICONS.get(name), PLATFORM_NAMES.get(name, name)
    return html.escape(f"{icon} {title}" if icon else title)


async def _switch(m: Message, command: CommandObject, on: bool) -> None:
    """/off and /on: stop reading a whole platform, or read it again, with no
    deploy and nothing else touched.

    The switch is the registry's: kept in the database, so a restart or a
    deploy leaves it as it was, and the source's supervisor stops or starts it
    at once. Its feeds, cursors and numbers stay as they are; what was read
    before /off still goes through the pipeline, and /on reads on from the
    cursors, as after a restart.
    """
    if not await _admin_only(m):
        return
    names, off = source_names(), store.sources_off()
    wanted = (command.args or "").strip().lower()
    if not wanted:
        await m.answer(_switches(names, off))
        return
    if wanted not in names:
        if wanted in PLATFORM_NAMES:
            # Loaded or not is SOURCES in .env, and that takes a deploy.
            answer = (f"Источник {wanted} на этом сервере не подключён - его включают в "
                      "SOURCES в .env и деплоем, а не командой.")
        else:
            answer = f"Нет источника «{html.escape(wanted)}»."
        await m.answer(f"{answer} Есть: {', '.join(names) or '-'}.")
        return
    label, who = _platform_label(wanted), m.from_user
    if not registry.switch(wanted, on, who.id, who.full_name[:64]):
        if on:
            await m.answer(f"Источник {label} и так включён. Как он - /status.")
        else:
            await m.answer(f"Источник {label} уже выключен: {_switched_by(off[wanted])}. "
                           f"Включить: /on {wanted}")
        return
    if on:
        await m.answer(
            f"▶️ Источник {label} включён и дочитывает пропущенное, как после перезапуска, - "
            "насколько платформа отдаёт старое. Как идёт - /status.")
        return
    answer = (f"⏸ Источник {label} выключен: оттуда ничего не читается до /on {wanted}. "
              "Что уже прочитано, дойдёт до карточек; выключение переживёт перезапуск и деплой.")
    if all(name in off or name == wanted for name in names):
        answer += "\n⚠️ Включённых источников не осталось - бот сейчас ничего не читает."
    await m.answer(answer)


def _switches(names: list[str], off: dict[str, dict]) -> str:
    """/off or /on with nothing after it: every source this host reads, on or
    off, and how to switch it."""
    if not names:
        return "Источников нет: ни один не подключён в SOURCES."
    lines = ["<b>Источники</b>"]
    for name in names:
        if name in off:
            lines.append(f"⏸ {_platform_label(name)} - выключен {_switched_by(off[name])} · "
                         f"<code>/on {name}</code>")
        else:
            lines.append(f"🟢 {_platform_label(name)} - читается · <code>/off {name}</code>")
    lines += ["", ("Выключенный источник не читается, пока его не включат; это переживает "
                   "перезапуск и деплой. Тап по команде копирует её.")]
    return "\n".join(lines)


# `/stats 7 дни` instead of a flag: the bot is answered from a phone, and a
# word is easier to type than a dash.
STATS_BY_DAY = {"дни", "дням", "по дням", "days"}
STATS_COHORTS = {"когорты", "когортам", "удержание", "cohorts"}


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
        f"Стек считается только по заказам моложе {ORDER_DAYS} дн. - счётчики живут дольше."
        if days > ORDER_DAYS else ""
    )
    titles = source_titles()
    data = store.stats_between(first, last)
    low = needle.lower()

    if low in STATS_BY_DAY:
        reports = [render_days(f"Статистика по дням {period}", store.stats_by_day(first, last), note)]
    elif low in STATS_COHORTS:
        # By the week of joining, whatever the days asked for: a cohort is
        # read against the weeks after it, not a period.
        reports = [render_cohorts(store.cohorts(COHORT_WEEKS))]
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
            product=product_numbers(first, last, data),
        )
    for blocks in reports:
        await _send_rich(m.chat.id, m.message_thread_id or 0, blocks)


def _ago(at: float) -> str:
    """How long ago, in the roughest unit that still means something."""
    if not at:
        return "никогда"
    return f"{registry.span(time.time() - at)} назад"


def _switched_by(entry: dict) -> str:
    """When and by whom a source was switched off — «19.11 14:02, Анна» —
    escaped, out of store.sources_off()."""
    who = entry.get("by_name") or (str(entry["by"]) if entry.get("by") else "")
    return ", ".join(part for part in (_moment(entry.get("at")), html.escape(who)) if part)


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
    # And a source switched off with /off: forgotten, it is one quiet feed
    # for ever, which nothing else on this screen would call wrong.
    off = store.sources_off()
    dark = [n for n in dict.fromkeys([*source_names(), *sorted(registry.health)]) if n in off]
    if len(dark) == 1:
        out.append(f"<p><mark>⏸ Выключен источник {e(dark[0])}: не читается до /on "
                   f"{e(dark[0])}</mark></p>")
    elif dark:
        out.append(f"<p><mark>⏸ Выключены источники {e(', '.join(dark))}: не читаются "
                   "до /on</mark></p>")
    out += [
        _missing_keys(),
        f"<p>⚙️ Процесс: {_uptime(registry.STARTED)} · очередь {store.pending_count()}</p>",
        "<h4>Источники</h4>",
    ]
    vitals = source_vitals()
    for name, state in sorted(registry.health.items()):
        if name in off:
            # Its error and its own lines are about reading, which it is not
            # doing: a listing "read up to two days ago" is what /off means.
            out.append(f"<p>⏸ <b>{e(name)}</b> · выключен {_switched_by(off[name])}</p>")
            out.append(_ul([f"успешный опрос {_ago(state['last_ok'])}",
                            f"включить: /on {e(name)}"]))
            continue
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
    out += ["<h4>🧠 Модели</h4>", _ul(chains), _ul(trouble), "<p>Подробно - /llm</p>"]
    # Nobody set up is every card stored, counted and sent to nobody, which
    # otherwise only the log says.
    readers = len(store.active_users())
    out.append(f"<p>👥 Пользователей: {store.count_users()} · 📤 Получают карточки: {readers}"
               + (" · ⚠️ карточкам некуда идти: /start в личке" if not readers else "")
               + "</p>")
    out.append(outbox_line())
    settings = [
        f"источники: {e(', '.join(cfg.sources))}",
        f"DRY_RUN: {'🧪 ДА - карточки не отправляются' if cfg.dry_run else 'нет'}",
        f"итоги дня в {cfg.recap_hour}:00 ({e(cfg.recap_tz)})",
        # Values, never secrets: this message lands in a chat that outlives it.
        "ключи: " + " · ".join(f"{name} {_secret(value)}" for name, value in _secrets()),
    ]
    # Collapsed: it changes once a month, and was half the message every time.
    out.append(f"<details><summary><b>Конфигурация</b></summary>{_ul(settings)}</details>")
    return [block for block in out if block]


def outbox_line() -> str:
    """/status on the outbox: how many messages wait, the cards among them and
    how long the oldest has, and the ones given up on today, which the log
    alone would otherwise say."""
    depth = store.outbox_depth()
    today = store.day()
    counters = store.delivery_stats(today, today)
    if depth["waiting"]:
        line = (f"📮 В очереди на отправку: {depth['waiting']}"
                f" (карточек {depth['cards']}, рассылки {depth['bulk']})"
                f" · самое старое {_ago(depth['oldest'])}")
    else:
        line = "📮 Очередь на отправку пуста"
    if lost := counters.get("delivery:lost"):
        line += f" · ⚠️ не доставлено сегодня: {lost}"
    if skipped := counters.get("delivery:skipped"):
        line += f" · пропущено: {skipped}"
    # A broadcast going out, which the bulk number alone does not name.
    for b in store.broadcasts_sending():
        line += (f"<br>📣 Рассылка #{b['id']}: доставлено {b['sent']} из {b['queued']}"
                 + (f", не доставлено {b['lost']}" if b["lost"] else "")
                 + (f", пропущено {b['skipped']}" if b["skipped"] else ""))
    return f"<p>{line}</p>"


# What each MODEL_* is for, in the words /status and /llm use.
ROLE_TITLES = {"MODEL_CHEAP": "stage 1", "MODEL_SMART": "stage 2"}
# A model's state at a glance, in the order a chain skips them: gone for good,
# paused, failing, answering.
LLM_MARKS = (("gone", "⛔"), ("paused", "⏸"), ("fails", "🟡"))
LLM_LEGEND = (
    "🟢 отвечает · 🟡 ошибки подряд · ⏸ на паузе, запросы идут к следующей · "
    "⛔ сама не вернётся: поправь ключ или MODEL_*"
)


def _llm_roles() -> list[tuple[list[str], list[str], str]]:
    """(roles, their variables, chain) for every role that runs. Roles on the
    same chain are one entry: two identical lines would read as two sets of
    models."""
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
            mark, note = "🔴", " - только резерв, платно" if up else " - ни одна"
        lines.append(f"{mark} {html.escape(', '.join(roles))}: отвечают {len(up)} из {len(chain)}"
                     + note)
        trouble.update({m["link"]: m for m in chain if _mark(m) != "🟢"})
    return lines, [f"{_mark(m)} {html.escape(_short(link))} - {_model_detail(m)[0]}"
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
                          " до моделей, вместо темы - причина</footer>")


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
        await m.answer(f"Заказов нет - в базе они живут {ORDER_DAYS} дн.")
        return
    for row in reversed(rows):  # oldest first, so the newest ends up at the bottom
        # As the admin's own card: their mark, the block, why a card nobody
        # else got was held back, and where it went.
        note = _reach(row["id"], json.loads(row["payload"]))
        await _send(m.chat.id, m.message_thread_id or 0,
                    *_card(row["id"], row, m.from_user.id, [note] if note else []))


def _reach(order_id: int, payload: dict) -> str:
    """/last's line on where a card went: how many users have it, how many
    are still owed it, how many it was given up on — or that it matched
    nobody. Nothing for a card held back on purpose: its banner says why."""
    if not match.deliverable(payload):
        return ""
    reach = store.reach(order_id)
    parts = [f"{label} {reach[key]}" for key, label in
             (("sent", "получили"), ("queued", "в очереди"), ("lost", "⚠️ не доставлено"))
             if reach[key]]
    if not parts:
        return "📭 <i>Никому не подошло</i>"
    return "📤 " + " · ".join(parts)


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
            "Использование: /block &lt;ключ, id или юзернейм&gt; - заблокировать автора без "
            "карточки, если бот видел его посты.\n"
            "/block @spambot - Telegram-юзернейм; u/name - Reddit; ник на HN или форуме\n"
            "/block telegram:123456789 - ключ, как в /blocked; в Telegram можно просто id\n"
            "/block @a @b reddit:c - несколько сразу: через пробел, запятую или с новой строки; "
            "слова без @, u/ или ключа - только через запятую или с новой строки"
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
            lines.append(f"{shown}: так зовут нескольких авторов - укажи ключ:")
            lines += [f"• <code>{html.escape(a['key'])}</code> {html.escape(a['name'] or '')}"
                      f" · постов: {a['posts']}" for a in hits[:BLOCK_CHOICES]]
            if len(hits) > BLOCK_CHOICES:
                lines.append(f"• и ещё {len(hits) - BLOCK_CHOICES}")
        else:
            lines.append(f"{shown}: за {cfg.journal_days} дн. постов от такого автора нет. "
                         "По имени ищутся @юзернеймы и ники, не отображаемые имена."
                         + (" Если это несколько авторов - раздели их запятыми."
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
            line = f"{shown}: уже в блоке - блок от {by}"
            lines.append(line + (f" · {at}" if (at := _moment(ban["at"])) else ""))
            continue
        name = a["name"][:200] if a["name"] else None
        store.block(a["key"], {"name": name, "by": who.id, "by_name": who.full_name[:64],
                               "at": store.now()})
        log.info("blocked %s by %s with /block", a["key"], who.id)
        blocked.append(a["key"])
        lines.append(f"🚫 {shown} - в блоке; постов за {cfg.journal_days} дн.: {a['posts']}.")
    lines.append("\nСнять - /unblock &lt;ключ или имя&gt;, список - /blocked.")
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
        out.append(f"<h4>Блок от {html.escape(by)}</h4>")
        out.append(_ul(
            f"<b>{html.escape(r['name'] or r['author'])}</b>"
            + (f" · {at}" if (at := _moment(r["at"])) else "")
            + f"<br><code>{html.escape(r['author'])}</code>"
            for r in blocked
        ))
    out.append("<footer>Разблокировать: /unblock &lt;ключ или имя&gt; - или кнопкой на карточке. "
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
        await m.answer("Использование: /unblock &lt;ключ или имя&gt; - список в /blocked.")
        return
    rows = store.list_blocked()
    # The key, then the name the block was stored under, then the id: what
    # /block finds an author by, so `/unblock CmdTrainer` lifts the u/CmdTrainer
    # that `/block CmdTrainer` blocked.
    hits = [r for r in rows if r["author"] == wanted] or [
        r for r in rows if r["name"] and _handle_of(r["name"]) == _handle_of(wanted)
    ] or [r for r in rows if _handle_of(wanted) in _ids_of(r["author"])]
    if not hits:
        await m.answer(f"«{html.escape(wanted)}» не в блоке. Список - /blocked.")
        return
    if len(hits) > 1:
        await m.answer(f"Под «{html.escape(wanted)}» несколько авторов - "
                       "укажи ключ из /blocked.")
        return
    key = hits[0]["author"]
    store.block(key, None)
    log.info("unblocked %s by %s", key, m.from_user.id if m.from_user else "?")
    await m.answer(f"Блок снят: {html.escape(hits[0]['name'] or key)}. Посты снова читаются.")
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
    """One message per platform, then how many users get cards.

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
            f"Нет платформы «{html.escape(wanted)}». Есть: {', '.join(described) or '-'}."
        )
        return
    messages, off = [], store.sources_off()
    for name, lines in described.items():
        if wanted and name != wanted:
            continue
        # Counted from the feeds, not from the lines: a source is free to print
        # a header or a footnote of its own.
        count = sum(_platform(key) == name for key in titles)
        heading = (f"{PLATFORM_ICONS.get(name, '')}"
                   f" {html.escape(PLATFORM_NAMES.get(name, name))} ({count})"
                   # Its feeds are listed all the same: /off keeps them.
                   + (" · ⏸ выключен" if name in off else ""))
        parts = _list_parts(lines)
        # The countries /geo gave this platform's feeds, under its last part:
        # a feed's line is the adapter's, and this is the core's to say.
        geo = {src: row["country"] for src, row in store.feed_countries().items()
               if _platform(src) == name and row["country"]
               and (src in titles or row["by"] is not None)}
        if geo:
            legends = legends | {name: [*legends.get(name, []), "🌐 Страна источника (/geo): "
                                        + ", ".join(f"{html.escape(titles.get(src) or src)} "
                                                    f"{code}" for src, code in geo.items())]}
        for n, part in enumerate(parts, 1):
            # The legend once, under the last part: it is about the whole list.
            last = n == len(parts)
            messages.append(
                f"<h3>{heading}{f' · {n}/{len(parts)}' if len(parts) > 1 else ''}</h3>"
                + (_ul(part) or "<p>- пусто</p>")
                + ("".join(f"<footer>{note}</footer>" for note in legends.get(name, []))
                   if last else "")
            )
    if not wanted:
        messages.append(f"<p><b>Получают карточки:</b> {len(store.active_users())}</p>")
    # A message per platform, or more than one for a long list: three hundred
    # subreddits are two, and put above the chats they would bury them.
    for page in messages:
        await _answer_rich(m, page)


# --- the owner's view: the users, a ban, a plan, a broadcast -------------------

def _spread(people: Iterable[users.User]) -> tuple[Counter, Counter, dict[str, Counter]]:
    """How many of `people` chose each section, and each niche, a user once;
    and how their profiles set each filter — the budget and «без бюджета» of those with orders on,
    the salary, «без зарплаты» and the formats left out of those with
    vacancies on, the countries and the places left out of everyone."""
    sections: Counter = Counter()
    chosen: Counter = Counter()
    filters = {key: Counter()
               for key in ("budget", "salary", "formats", "markets", "regions", "places",
                           "hide")}
    people = list(people)
    for user in people:
        # Once a user, whatever number of their profiles chose it.
        wanted = user.wanted
        sections.update(wanted.sections)
        chosen.update(n.key for n in wanted.chosen())
    for user, s in ((u, s) for u in people for s in u.active_profiles):
        if not user.allows.filters:
            continue
        if "order" in s.sections:
            filters["budget"][s.min_budget_usd] += 1
            filters["hide"]["budget"] += not s.show_no_budget
        if "vacancy" in s.sections:
            filters["salary"][s.min_salary_usd] += 1
            filters["hide"]["salary"] += not s.show_no_salary
            filters["formats"].update(s.exclude_formats)
        filters["markets"].update(m.country for m in users.MARKETS if s.leaves_out(m))
        if s.home_region:
            filters["regions"][s.home_region] += 1
        if account.places_apply():
            filters["places"].update(s.exclude_places)
    return sections, chosen, filters


# What /users takes after it, by the list it gives.
USERS_QUIET = {"тихие", "тихих", "quiet"}
USERS_TOP = {"топ", "top"}
USERS_ALL = {"все", "всех", "all"}


@dp.message(Command("users"))
async def cmd_users(m: Message, command: CommandObject | None = None) -> None:
    """How many users there are, came and used the bot this week, in which
    state; what the ones who get cards chose and how they set their filters;
    the newest of them. `/users тихие`: whose feed has been on and empty all
    week. `/users топ`: who wrote to the most clients this week. `/users все`:
    every user, newest first, a line each, over as many messages as it takes."""
    if not await _admin_only(m):
        return
    today, week = store.day(), store.day(1 - texts.WEEK)
    what = ((command.args if command else "") or "").strip().lower()
    if what in USERS_QUIET:
        await m.answer(texts.quiet_html(store.quiet_users(week, today)))
        return
    if what in USERS_TOP:
        await m.answer(texts.top_html(store.top_users(week, today, texts.TOP_USERS)))
        return
    if what in USERS_ALL:
        for page in _pages(texts.all_users_html(store.latest_users(-1)).split("\n")):
            await m.answer(page)
        return
    if what:
        await m.answer(texts.USERS_USAGE)
        return
    sections, chosen, filters = _spread(store.active_users())
    await m.answer(texts.users_html(
        store.user_counts(week, today), store.user_counts(today, today),
        sections, chosen, store.latest_users(texts.LATEST_USERS), filters,
        store.group_counts(week, today)))


async def _named(m: Message, command: CommandObject, name: str) -> users.User | None:
    """The user an admin named after /<name>, by id or @username — or None,
    with the answer that says why already given."""
    words = (command.args or "").split()
    if not words:
        await m.answer(texts.user_usage(name))
        return None
    found = store.find_user(words[0])
    if found is None:
        await m.answer(texts.user_not_found(words[0]))
    return found


@dp.message(Command("user"))
async def cmd_user(m: Message, command: CommandObject) -> None:
    """One user: who, where they stand, their plan and where it came from,
    since when and when last, their last invoices, their settings, and the
    numbers /me shows them."""
    if not await _admin_only(m):
        return
    if (user := await _named(m, command, "user")) is None:
        return
    spans, kept = account.own_numbers(user)
    text = texts.user_html(user, spans, kept, admin=user.id in ADMINS,
                           places=account.places_apply(), groups=store.groups_of(user.id),
                           source=store.plan_source(user.id),
                           invoices=store.invoices(user.id, texts.USER_INVOICES))
    # Paged: five full profiles of a Pro user, their groups and their numbers
    # run past 4096 characters, and Telegram refuses the whole message — the
    # admin got nothing at all. Every line of it is whole HTML.
    for page in _pages(text.split("\n")):
        await m.answer(page)


@dp.message(Command(re.compile(r"user_(\d+)")))
async def cmd_user_link(m: Message, command: CommandObject) -> None:
    """`/user_<id>`: /user by a tap, the way /users and its lists write each
    of their rows (texts.user_link)."""
    await cmd_user(m, CommandObject(prefix="/", command="user",
                                    args=command.regexp_match.group(1)))


@dp.message(Command("ban"))
async def cmd_ban(m: Message, command: CommandObject) -> None:
    """Close the bot to a user: no cards, no broadcast, «Доступ к боту закрыт»
    to everything (account.Gate). Whatever is queued for them is dropped now,
    not when its turn comes, and their open invoices are closed. An admin is
    refused: a ban does not hold them, and saying it did would be a lie."""
    if not await _admin_only(m):
        return
    if (user := await _named(m, command, "ban")) is None:
        return
    if user.id in ADMINS:
        await m.answer(texts.ban_admin(user))
        return
    if not store.ban(user.id):
        await m.answer(texts.already_banned(user))
        return
    dropped = store.outbox_skip(user.id)
    _poke()  # the sender reads the queue again, without their rows
    # Their open invoices too: a plan bought by an account that cannot use
    # it is the admins' to return (billing reads them again, as any expired).
    closed = store.payments_expire(user.id, "banned")
    log.info("user %s banned by %s: %d queued message(s) dropped, %d open invoice(s) closed",
             user.id, m.from_user.id, dropped, closed)
    await m.answer(texts.banned(user, dropped))
    # A broadcast whose last rows were theirs is done now.
    await _settled()


@dp.message(Command("unban"))
async def cmd_unban(m: Message, command: CommandObject) -> None:
    """Lift a ban: the bot answers them again, and cards come by their
    settings from the next order on — what was dropped stays dropped."""
    if not await _admin_only(m):
        return
    if (user := await _named(m, command, "unban")) is None:
        return
    if not store.ban(user.id, False):
        await m.answer(texts.not_banned(user))
        return
    log.info("user %s unbanned by %s", user.id, m.from_user.id)
    await m.answer(texts.unbanned(user))


# Callback data of /forget's confirmation: `forget:<user id>:1:<stamp>` to
# erase, `forget:<user id>:0` to cancel — what it does, on the button, and on
# «Стереть» a stamp of what the preview showed (_forget_stamp). Nothing is
# kept between the command and the tap: the tap reads the store again and
# erases only while what the preview showed still holds, so an old preview
# never takes a plan paid for since, and one on an old copy erases nothing
# twice.
FORGET = "forget:"
_FORGET_REF = re.compile(r"([0-9]{1,18}):([01])(?::([0-9a-f]{8}))?")


def _forget_stamp(user_id: int, found: dict[str, int]) -> str:
    """What a /forget preview showed that must still hold when its «Стереть»
    is tapped, in 8 hex characters: whose record it is (when they came),
    their plan and its end, their payments — all, paid and open — their
    groups and the ban. The counts that move with every card — the numbers,
    the marks, the cards and the queue — are left out: a card arriving
    between the preview and the tap is no reason to ask again."""
    user = store.user(user_id)
    shown = [[user.joined, user.plan, user.paid_until] if user else None,
             *(found[key] for key in ("user", "banned", "payments", "paid", "open", "groups"))]
    return hashlib.sha256(json.dumps(shown).encode()).hexdigest()[:8]


def _unforgettable(user_id: int) -> str | None:
    """Why a person is not erased now, if they are not: an admin, whose rows
    are the team's work, or the owner of a Team group whose feed goes to a
    chat other people read."""
    if user_id in ADMINS:
        return texts.forget_admin(user_id)
    if running := store.running_groups(user_id):
        return texts.forget_running(user_id, running)
    return None


@dp.message(Command("forget"))
async def cmd_forget(m: Message, command: CommandObject) -> None:
    """A person's data erased on their request (store.forget): what the
    store keeps of them shown first — what goes, and what stays — with
    «Стереть» and «Отмена»; nothing goes before the tap. By @username, or by
    id, which also finds someone who never pressed /start: a group's member
    who pressed «Беру»."""
    if not await _admin_only(m):
        return
    words = (command.args or "").split()
    if not words:
        await m.answer(texts.user_usage("forget"))
        return
    ref = words[0]
    if ref.isascii() and ref.isdigit() and len(ref) <= 18:
        user_id, user = int(ref), store.user(int(ref))
    elif (user := store.find_user(ref)) is None:
        await m.answer(texts.user_not_found(ref))
        return
    else:
        user_id = user.id
    if (refusal := _unforgettable(user_id)) is not None:
        await m.answer(refusal)
        return
    found = store.footprint(user_id)
    if not any(found[key] for key in store.ERASED):
        await m.answer(texts.forget_nothing(user_id))
        return
    markup = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=texts.FORGET_BUTTON, style=ButtonStyle.DANGER,
                             callback_data=f"{FORGET}{user_id}:1:{_forget_stamp(user_id, found)}"),
        InlineKeyboardButton(text=texts.FORGET_CANCEL, callback_data=f"{FORGET}{user_id}:0"),
    ]])
    await m.answer(texts.forget_preview(user, user_id, found, store.plan_source(user_id)),
                   reply_markup=markup)


@dp.callback_query(F.data.startswith(FORGET))
async def cb_forget(q: CallbackQuery) -> None:
    """«Стереть» or «Отмена» under /forget's confirmation. Admins only. The
    confirmation is replaced by what was done, which names the id alone, so
    the admin's chat keeps no name of a person erased. Logged with the
    counts, and nothing of who it was."""
    if q.from_user.id not in ADMINS:
        await _answer(q, texts.FORGET_ADMINS, alert=True)
        return
    ref = _FORGET_REF.fullmatch(q.data.removeprefix(FORGET))
    if ref is None:
        await _answer(q, texts.STALE)
        return
    user_id, done = int(ref[1]), None
    if ref[2] == "0":
        said = texts.FORGET_CANCELLED
    elif (refusal := _unforgettable(user_id)) is not None:
        said = refusal
    elif not any((found := store.footprint(user_id))[key] for key in store.ERASED):
        said = texts.forget_nothing(user_id)
    elif ref[3] != _forget_stamp(user_id, found):
        # They came back, paid, or were banned since the preview was drawn —
        # or it is a button of before the stamp: what the admin read is not
        # what a tap would erase now.
        said = texts.forget_stale(user_id)
    elif (done := store.forget(user_id)) is None:
        # The store refuses on its own too, whatever the caller checked.
        said = texts.forget_running(user_id, store.running_groups(user_id))
    elif not any(done[key] for key in store.ERASED):
        said = texts.forget_nothing(user_id)
    else:
        _poke()  # the sender reads the queue again, without their rows
        log.info("a person's data erased on request by admin %s: %s", q.from_user.id,
                 ", ".join(f"{key} {n}" for key, n in done.items() if n))
        said = texts.forget_done(user_id, done)
    await _answer(q)
    chat = q.message.chat.id if q.message else q.from_user.id
    try:
        if q.message is None:
            raise LookupError("no message to edit")
        await bot.edit_message_text(said, chat_id=chat, message_id=q.message.message_id,
                                    link_preview_options=NO_PREVIEW, reply_markup=None)
    except (LookupError, TelegramBadRequest, TelegramForbiddenError):
        await _send(chat, 0, said)
    if done is not None:
        # A broadcast whose last rows were theirs is done now.
        await _settled()


@dp.message(Command("plan"))
async def cmd_plan(m: Message, command: CommandObject) -> None:
    """A user's plan, shown or set — the groundwork of a paid one — or a
    group's, by its chat id. Only a plan users.plans() names is set, and what
    it allows is users.allows' alone: nothing here reads the name. A group's
    plan goes to a group only, and a person's to a person; the default plan
    to either, which ends a plan."""
    if not await _admin_only(m):
        return
    words = (command.args or "").split()
    if not words:
        await m.answer(texts.PLAN_USAGE)
        return
    if len(words) > 1 and words[1].lower() not in users.plans():
        await m.answer(texts.plan_unknown(words[1]))
        return
    if words[0].startswith("-"):
        ref = words[0][1:]
        user = store.group_at(-int(ref)) if ref.isascii() and ref.isdigit() and len(ref) <= 18 \
            else None
        if user is None:
            await m.answer(texts.group_not_found(words[0]))
            return
    elif (user := store.find_user(words[0])) is None:
        await m.answer(texts.user_not_found(words[0]))
        return
    if len(words) == 1:
        await m.answer(texts.plan_shown(user))
        return
    plan = words[1].lower()
    days = words[2] if len(words) > 2 else ""
    if days and not (days.isdigit() and 1 <= int(days) <= 3650) or len(words) > 3:
        await m.answer(texts.PLAN_DAYS)
        return
    # The default plan has no end; any other ends in `days`, or never.
    until = store.now() + int(days) * users.DAY if days and users.ends(plan) else None
    if users.ends(plan) and users.allows(plan).group != bool(user.group):
        if user.group:
            await m.answer(texts.plan_wrong_kind(user))
            return
        # A group's plan for a person: a new group of theirs, sent its link
        # to add the bot, as a paid Team would be.
        group = store.give_group(user.id, plan, until, billing.given)
        log.info("group %s: plan %s until %s given to user %s, by %s",
                 group.group, plan, until, user.id, m.from_user.id)
        await m.answer(texts.group_given(group, user))
        return
    if user.group:
        changed = store.set_group_plan(user.group, plan, until)
        after = store.group(user.group)
    else:
        changed = store.set_plan(user.id, plan, until, billing.given)
        after = store.user(user.id)
    if changed:
        log.info("%s %s: plan %s -> %s until %s, by %s", "group" if user.group else "user",
                 user.group or user.id, user.plan, plan, until, m.from_user.id)
    await m.answer(texts.plan_set(after or user, changed))


@dp.message(Command("invoice"))
async def cmd_invoice(m: Message, command: CommandObject) -> None:
    """`/invoice <номер>`: one invoice whole, by the number every notice
    about money tells its payer to name to support — `#17` and `№17` as
    they would write it — with what Heleket's cabinet finds it by."""
    if not await _admin_only(m):
        return
    words = (command.args or "").split()
    ref = words[0].lstrip("#№") if len(words) == 1 else ""
    if not (ref.isascii() and ref.isdigit() and len(ref) <= 18):
        await m.answer(texts.INVOICE_USAGE)
        return
    if (row := store.payment(int(ref))) is None:
        await m.answer(texts.invoice_not_found(ref))
        return
    group = store.group(row["group_id"]) if row["group_id"] else None
    await m.answer(texts.invoice_html(row, store.user(row["user_id"]), group,
                                      billing._order_id(row)))


@dp.message(Command("refund"))
async def cmd_refund(m: Message, command: CommandObject) -> None:
    """`/refund <номер>`: the Telegram Stars paid on an invoice back to its
    payer — what a request to support, or a payment that bought nothing and
    could not be given back by itself, comes to. The plan it bought is left
    as it is: /plan sets it, if it should change."""
    if not await _admin_only(m):
        return
    words = (command.args or "").split()
    ref = words[0].lstrip("#№") if len(words) == 1 else ""
    if not (ref.isascii() and ref.isdigit() and len(ref) <= 18):
        await m.answer(texts.REFUND_USAGE)
        return
    if (row := store.payment(int(ref))) is None:
        await m.answer(texts.invoice_not_found(ref))
        return
    # What became of it billing.refund logs itself; its answer is the admin's.
    log.info("/refund %s by %s", row["id"], m.from_user.id)
    await m.answer(await billing.refund(bot, row))


@dp.message(Command("promo"))
async def cmd_promo(m: Message, command: CommandObject) -> None:
    """The promo codes: all of them; one made or given other terms, its end to
    the minute by the bot's clock (RECAP_TZ); or one stopped. A discount and
    not a plan given: /plan does that."""
    if not await _admin_only(m):
        return
    words = (command.args or "").split()
    if not words:
        await m.answer(texts.promo_list(store.promo_codes()))
        return
    code = users.code_word(words[0])
    if code and len(words) == 2 and words[1].lower() in ("стоп", "stop"):
        if (found := store.promo_code(code)) is None:
            await m.answer(texts.promo_unknown(code))
            return
        until = min(found.until, store.now())
        percent, uses = found.percent, found.uses
    else:
        try:
            percent, uses = int(words[1].rstrip("%")), int(words[2])
            end = datetime.strptime(" ".join(words[3:]), "%d.%m.%Y %H:%M")
            until = int(end.replace(tzinfo=config.tz()).timestamp())
        except (ValueError, IndexError, OverflowError):
            percent = uses = until = 0
        if not (code and 1 <= percent <= 99 and 1 <= uses <= 10**6):
            await m.answer(texts.promo_usage())
            return
        if until <= store.now():
            await m.answer(texts.PROMO_PAST + html.escape(" ".join(words[3:])))
            return
    store.promo_set(code, percent, uses, until)
    log.info("promo code %s: -%s%% for %s until %s, by %s", code, percent, uses, until,
             m.from_user.id)
    await m.answer(texts.promo_shown(store.promo_code(code)))


# Callback data of the broadcast preview's buttons: `bc:<broadcast id>:<1 to
# send, 0 to cancel>`. The text is in `broadcasts`, never on the button — it
# is far past 64 bytes — so a tap after a restart still finds it.
BROADCAST = "bc:"
# The command in front of the text, as the message's HTML spells it.
_BROADCAST_HEAD = re.compile(r"^/broadcast(?:@\w+)?\s*", re.IGNORECASE)


@dp.message(Command("broadcast"))
async def cmd_broadcast(m: Message, command: CommandObject) -> None:
    """`/broadcast <text>`: the text kept as a draft and shown back exactly as
    every reader will get it — its bold, italics and links too — with
    «Отправить» and «Отмена». Nothing goes before «Отправить»."""
    if not await _admin_only(m):
        return
    plain = (command.args or "").strip()
    if not plain:
        await m.answer(texts.BROADCAST_USAGE)
        return
    if len(plain) > texts.BROADCAST_CHARS:
        await m.answer(texts.broadcast_too_long(len(plain)))
        return
    text = _BROADCAST_HEAD.sub("", m.html_text, count=1).strip()
    broadcast_id = store.broadcast_draft(m.from_user.id, text)
    markup = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=texts.BROADCAST_SEND, style=ButtonStyle.PRIMARY,
                             callback_data=f"{BROADCAST}{broadcast_id}:1"),
        InlineKeyboardButton(text=texts.BROADCAST_CANCEL,
                             callback_data=f"{BROADCAST}{broadcast_id}:0"),
    ]])
    await m.answer(texts.broadcast_preview(text, len(store.audience())), reply_markup=markup,
                   link_preview_options=NO_PREVIEW)


@dp.callback_query(F.data.startswith(BROADCAST))
async def cb_broadcast(q: CallbackQuery) -> None:
    """«Отправить» or «Отмена» under a preview. Admins only. «Отправить»
    queues the text in the outbox for every user who takes messages
    (store.audience, as they are at the tap), at OUTBOX_BULK: cards go first
    and the broadcast in the room they leave, at Telegram's pace. A second
    tap, on this copy or after a restart, sends nothing twice: the draft is
    sent once (store.broadcast_send)."""
    if q.from_user.id not in ADMINS:
        await _answer(q, texts.BROADCAST_ADMINS, alert=True)
        return
    ref = _INTENT_REF.fullmatch(q.data.removeprefix(BROADCAST))
    row = store.broadcast(int(ref[1])) if ref else None
    if row is None:
        await _answer(q, texts.BROADCAST_GONE, alert=True)
        return
    broadcast_id, chat = row["id"], q.message.chat.id if q.message else q.from_user.id
    if row["state"] != "draft":
        await _answer(q, texts.broadcast_state(broadcast_id, row["state"]))
    elif ref[2] == "0":
        store.broadcast_cancel(broadcast_id)
        await _answer(q, texts.BROADCAST_CANCELLED)
        await _send(chat, 0, texts.BROADCAST_CANCELLED)
    else:
        readers = store.audience()
        if cfg.dry_run:
            store.broadcast_send(broadcast_id, [])
            log.info("[dry-run] would broadcast #%s to %d user(s):\n%s\n", broadcast_id,
                     len(readers), row["text"])
            said = texts.BROADCAST_DRY
        else:
            queued = store.broadcast_send(broadcast_id, readers)
            _poke()
            if queued:
                log.info("broadcast #%s by %s queued for %d user(s)", broadcast_id,
                         q.from_user.id, queued)
            said = (texts.broadcast_queued(broadcast_id, queued) if queued
                    else texts.BROADCAST_NOBODY if queued == 0
                    else texts.broadcast_state(broadcast_id, "sending"))
        await _answer(q)
        await _send(chat, 0, said)
    # The preview's buttons have done their work, whichever it was.
    if q.message:
        try:
            await bot.edit_message_reply_markup(chat_id=chat, message_id=q.message.message_id,
                                                reply_markup=None)
        except (TelegramBadRequest, TelegramForbiddenError):
            log.debug("broadcast #%s: the preview's buttons stay", broadcast_id)
