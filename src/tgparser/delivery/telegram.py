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
not turn into two messages per order for everyone.
"""

import asyncio
import html
import json
import logging
import os
from collections import Counter
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatType, ParseMode
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputRichBlock,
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

from ..core import config, store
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


async def _no_sources(_: str) -> str:
    return "Управление источниками недоступно: ни один источник его не поддерживает."


# Set by main() from whichever enabled source offers them. Telegram does; a
# source configured entirely from the environment, like Reddit, does not.
add_source: Callable[[str], Awaitable[str]] = _no_sources
drop_source: Callable[[str], Awaitable[str]] = _no_sources
# Lines for /list, already escaped, contributed by the sources themselves —
# what is worth showing about a feed is the adapter's business, not the bot's.
describe_sources: Callable[[], list[str]] = list
# The footnotes those lines need, printed at the bottom of /list.
sources_legend: Callable[[], list[str]] = list
# {Post.source: readable name}, filled in from the registry.
source_titles: Callable[[], dict[str, str]] = dict


def is_admin(m: Message) -> bool:
    return bool(m.from_user and m.from_user.id in ADMINS)


# --- rendering ---------------------------------------------------------------

# Why stage 2 refused to call something an order. Shown on the card rather than
# used to silently drop it — the operator is the one who decides.
REJECT_LABELS = {
    "not_dev": "не разработка",
    "vacancy": "вакансия в штат, не заказ",
    "ad": "реклама",
    "self_promo": "самопиар или резюме",
    "digest": "дайджест из нескольких вакансий",
    "no_task": "нет задачи, только обещание денег",
}


def render(payload: dict, links: list[str]) -> str:
    e = lambda v: html.escape(str(v))  # noqa: E731
    lines = []
    if payload.get("tier") == "b":
        reason = REJECT_LABELS.get(payload.get("reject"), "не подтверждено цитатой")
        lines.append(f"<i>Спорное · {e(reason)}</i>")
    lines.append(f"<b>{e(payload.get('role') or 'Заказ')}</b>")

    if stack := payload.get("stack"):
        lines.append(f"🧩 {e(', '.join(stack))}")
    if budget := payload.get("budget"):
        lines.append(f"💰 {e(budget)}")
    if desc := payload.get("description"):
        lines.append(f"\n{e(desc)}")
    if flags := payload.get("red_flags"):
        lines.append("\n⚠️ " + "\n⚠️ ".join(e(f) for f in flags))
    if client := payload.get("client"):
        lines.append(f"\n👤 {e(client)}")

    if len(links) == 1:
        lines.append(f'\n<a href="{e(links[0])}">Источник</a>')
    elif links:
        joined = " · ".join(f'<a href="{e(u)}">{i + 1}</a>' for i, u in enumerate(links))
        lines.append(f"\n🔁 Найдено в {len(links)} чатах: {joined}")

    return _clip(lines)


def _clip(lines: list[str]) -> str:
    """Telegram rejects anything over 4096 characters."""
    text = "\n".join(lines)
    return text if len(text) <= 4096 else text[:4090] + "…"


def _keyboard(order_id: int, payload: dict) -> InlineKeyboardMarkup | None:
    """The draft button, when there is a draft. Callback data is just the order
    id — the text itself lives in the payload and outlives a restart."""
    if not payload.get("reply"):
        return None
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✍️ Черновик ответа", callback_data=f"reply:{order_id}")]
        ]
    )


def render_draft(payload: dict) -> str:
    """The draft as a code block: Telegram gives those a one-tap copy."""
    return (
        f"✍️ <b>Черновик ответа</b> — {html.escape(payload.get('role') or 'заказ')}\n"
        f"<i>Сгенерирован по шаблону, перечитай перед отправкой.</i>\n\n"
        f"<pre>{html.escape(str(payload.get('reply') or ''))}</pre>"
    )


# A topic off a forum job board, as it arrived by mail. No tier and no model
# behind it: the letter is one topic, already written by the client.
FORUM_LABELS = {"ours": "🎯 наш", "any": "общий"}


def render_forum(item: dict) -> str:
    """Card for a forum topic. Every field comes from the letter itself, so the
    body is escaped rather than parsed — it is markdown, not HTML."""
    e = lambda v: html.escape(str(v))  # noqa: E731
    label = FORUM_LABELS.get(item.get("label", "any"), FORUM_LABELS["any"])
    lines = [f"<i>{e(item.get('forum') or 'форум')} · {e(label)}</i>",
             f"<b>{e(item.get('title') or 'Новая тема')}</b>"]
    if who := item.get("sender"):
        lines.append(f"👤 {e(who)}")
    if body := item.get("body"):
        lines.append(f"\n{e(body)}")
    if link := item.get("link"):
        lines.append(f'\n<a href="{e(link)}">Тема на форуме</a>')
    return _clip(lines)


# Header first, then the columns that answer "is this source worth keeping".
STATS_COLUMNS = (
    ("Источник", None),
    ("Прочитано", "seen"),
    ("Прошло", "passed"),
    ("Заказы", "orders"),
    ("Спорные", "maybe"),
)
# A phone renders maybe two dozen table rows before it stops being a report.
STATS_ROWS = 25


def _cell(text: str, first: bool = False, header: bool = False) -> RichBlockTableCell:
    return RichBlockTableCell(
        align="left" if first else "right", valign="middle", text=text, is_header=header or None
    )


def render_stats(
    header: str, data: dict[str, dict[str, int]], titles: dict[str, str], payloads: list[dict]
) -> list:
    """One report shared by /stats and the daily recap, as rich message blocks.

    Blocks carry their own structure, so nothing here is HTML: chat titles go
    over the wire as plain strings and cannot inject markup.
    """
    blocks: list = [InputRichBlockSectionHeading(text=header, size=2)]
    if not data:
        blocks.append(InputRichBlockParagraph(text="Ни одного сообщения за период."))
        return blocks

    def total(kind: str) -> int:
        return sum(c.get(kind, 0) for c in data.values())

    summary = [
        f"{label} {total(kind)}"
        for kind, label in (
            ("seen", "прочитано"),
            ("smart", "разобрано"),
            ("orders", "заказов"),
            ("maybe", "спорных"),
            ("replies", "черновиков"),
            ("dupes", "дублей"),
            ("dropped", "мимо"),
        )
        if total(kind)
    ]
    blocks.append(InputRichBlockParagraph(text=[RichTextBold(text="Итого: "), " · ".join(summary)]))

    # Sources that produced orders first — that is the number that decides
    # whether a chat is worth keeping on the list.
    ranked = sorted(
        data.items(), key=lambda kv: (-kv[1].get("orders", 0), -kv[1].get("seen", 0))
    )
    cells = [[_cell(name, first=i == 0, header=True) for i, (name, _) in enumerate(STATS_COLUMNS)]]
    for source, c in ranked[:STATS_ROWS]:
        cells.append(
            [_cell(titles.get(source) or source, first=True)]
            + [_cell(str(c.get(kind, 0))) for _, kind in STATS_COLUMNS[1:]]
        )
    blocks.append(InputRichBlockTable(cells=cells, is_bordered=True, is_striped=True))
    if len(ranked) > STATS_ROWS:
        blocks.append(
            InputRichBlockParagraph(text=f"Показаны {STATS_ROWS} источников из {len(ranked)}.")
        )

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

    rejects = Counter()
    for counters in data.values():
        for kind, n in counters.items():
            if kind.startswith("rej:"):
                rejects[kind[4:]] += n
    if rejects:
        blocks.append(
            InputRichBlockParagraph(
                text=[
                    RichTextBold(text="Отсеяно: "),
                    " · ".join(
                        f"{REJECT_LABELS.get(reason, reason)} {n}"
                        for reason, n in rejects.most_common()
                    ),
                ]
            )
        )

    blocks.append(
        InputRichBlockFooter(
            text="Заказы уходят в привязанные ветки и в личку, спорные — только в личку."
        )
    )
    return blocks


def _plain(node: object) -> str:
    """Flat text of a block tree. Used for dry-run logs and as the fallback body
    when the server will not take a rich message."""
    if isinstance(node, str):
        return node
    if isinstance(node, list):
        if node and isinstance(node[0], RichBlockTableCell):
            sep = " · "  # a table row
        else:
            # Blocks stack, but a paragraph's own pieces are one line of text.
            sep = "\n" if node and isinstance(node[0], InputRichBlock) else ""
        return sep.join(filter(None, (_plain(n) for n in node)))
    for attr in ("text", "cells", "blocks", "items"):
        if (child := getattr(node, attr, None)) is not None:
            return _plain(child)
    return ""


# --- delivery ----------------------------------------------------------------

def _destinations(tier: str = "a") -> list[tuple[int, int]]:
    """(chat_id, thread_id) pairs. thread_id 0 means no topic.

    Tier B never reaches a bound group: those feeds are read by a whole team, and
    a doubtful card there costs more attention than it saves."""
    dests = [(t["chat_id"], t["thread_id"]) for t in store.list_targets()] if tier == "a" else []
    dests += [(uid, 0) for uid in store.list_subscribers()]
    return dests


async def _send(
    chat_id: int, thread_id: int, text: str, markup: InlineKeyboardMarkup | None = None
) -> Message | None:
    try:
        return await bot.send_message(
            chat_id, text,
            message_thread_id=thread_id or None,
            link_preview_options=NO_PREVIEW,
            reply_markup=markup,
        )
    except TelegramRetryAfter as exc:
        await asyncio.sleep(exc.retry_after + 1)
        return await _send(chat_id, thread_id, text, markup)
    except TelegramForbiddenError:
        # Blocked, kicked, or the topic was deleted: stop trying forever.
        log.warning("dropping unreachable destination %s/%s", chat_id, thread_id)
        store.remove_target(chat_id, thread_id)
        store.remove_subscriber(chat_id)
    except TelegramBadRequest:
        log.exception("send failed for %s/%s", chat_id, thread_id)
    return None


async def _send_rich(chat_id: int, thread_id: int, blocks: list) -> None:
    try:
        await bot.send_rich_message(
            chat_id, InputRichMessage(blocks=blocks), message_thread_id=thread_id or None
        )
    except TelegramRetryAfter as exc:
        await asyncio.sleep(exc.retry_after + 1)
        await _send_rich(chat_id, thread_id, blocks)
    except (TelegramBadRequest, TelegramForbiddenError):
        # Covers a server that does not know sendRichMessage yet. The numbers
        # matter more than the layout, and _send handles a dead destination.
        log.warning("rich send failed for %s/%s, falling back to text", chat_id, thread_id)
        await _send(chat_id, thread_id, _plain(blocks))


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
    text = render(payload, links)
    tier = payload.get("tier", "a")
    markup = _keyboard(order_id, payload)
    if cfg.dry_run:
        log.info("[dry-run] would send order %s (tier %s):\n%s\n", order_id, tier, text)
        if payload.get("reply"):
            log.info("[dry-run] draft reply for order %s:\n%s\n", order_id, payload["reply"])
        return
    for chat_id, thread_id in _destinations(tier):
        msg = await _send(chat_id, thread_id, text, markup)
        if msg:
            store.record_delivery(order_id, chat_id, thread_id, msg.message_id)


async def deliver_forum(item: dict) -> None:
    """A forum topic goes everywhere a clean order goes.

    No deliveries row is kept: a mailed topic has no repost to fold into it
    later, so there is never a card to edit.

    Raises only when Telegram itself would not take the card — an outage, not a
    destination that is simply gone. The mailbox reader reads a raised send as
    "this letter was not delivered" and keeps it for another cycle, so the
    distinction is what stands between a lost order and a feed that retries one
    undeliverable card forever. A card `_send` rejects outright (a deleted topic
    answers `TelegramBadRequest`, which does not drop the destination) is as
    delivered as it will ever be: logged, and not worth stopping the mailbox for.
    """
    text = render_forum(item)
    if cfg.dry_run:
        log.info("[dry-run] would send forum topic %s:\n%s\n", item.get("topic_id"), text)
        return
    sent = retryable = 0
    for chat_id, thread_id in _destinations("a"):
        try:
            sent += bool(await _send(chat_id, thread_id, text))
        except (TelegramNetworkError, TelegramServerError):
            # The two that say nothing about this card or this destination.
            retryable += 1
            log.warning("forum card to %s/%s failed, will retry", chat_id, thread_id)
        except TelegramAPIError:
            # Everything else aiogram raises past _send is permanent for this
            # destination: a group migrated to a supergroup under its old id, a
            # chat that is gone, a token that is not valid. All of them are
            # siblings of TelegramBadRequest rather than subclasses, so none of
            # them is swallowed upstream, and none of them improves by waiting.
            log.exception("forum card to %s/%s refused", chat_id, thread_id)
    if retryable and not sent:
        raise TelegramAPIError(method=None, message="forum card reached no destination")


async def refresh(order_id: int, payload: dict, links: list[str]) -> None:
    """A repost showed up: rewrite the already-sent notification in place."""
    text = render(payload, links)
    if cfg.dry_run:
        log.info("[dry-run] would edit order %s to %d links:\n%s\n", order_id, len(links), text)
        return
    markup = _keyboard(order_id, payload)
    for d in store.list_deliveries(order_id):
        try:
            await bot.edit_message_text(
                text, chat_id=d["chat_id"], message_id=d["message_id"],
                link_preview_options=NO_PREVIEW, reply_markup=markup,
            )
        except TelegramRetryAfter as exc:
            # ponytail: edits are rate-limited harder than sends; if reposts ever
            # get bursty, batch link updates behind a short debounce instead.
            await asyncio.sleep(exc.retry_after + 1)
        except (TelegramBadRequest, TelegramForbiddenError):
            log.debug("edit skipped for order %s", order_id)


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
            blocks = render_stats(
                f"Итоги за {yesterday}",
                store.stats_between(yesterday, yesterday),
                source_titles(),
                store.order_payloads(yesterday, yesterday),
            )
            if cfg.dry_run:
                log.info("[dry-run] would send recap:\n%s\n", _plain(blocks))
                continue
            for user_id in store.list_subscribers():
                await _send_rich(user_id, 0, blocks)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("recap failed")


# --- commands ----------------------------------------------------------------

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


@dp.message(Command("start"), F.chat.type == ChatType.PRIVATE)
async def cmd_start(m: Message) -> None:
    store.add_subscriber(m.chat.id)
    text = (
        "Подписка на заказы включена. ✅\n\n"
        "Сюда приходят и чистые заказы, и спорные — те, что не прошли строгий "
        "фильтр, но выбрасывать их рано. В привязанные ветки уходят только чистые.\n\n"
        "Под карточкой заказа есть кнопка «Черновик ответа» — нажми, и готовое "
        "первое сообщение клиенту придёт сюда, в личку.\n\n"
        f"Каждый день в {cfg.recap_hour}:00 сюда придут итоги за прошлые сутки.\n\n"
        "Доступные команды:\n"
        "/start — подписаться на заказы\n"
        "/stop — отписаться"
    )
    if is_admin(m):
        text += (
            "\n\nАдмин-команды:\n"
            "/list — источники, ветки, подписки\n"
            "/stats [дней] — сколько сообщений разобрано по каждому чату\n"
            "/add @chat — добавить чат, канал или инвайт t.me/+hash\n"
            "/remove @chat — убрать из мониторинга (можно по id из /list)\n"
            "/bind — привязать ветку для заказов (вызвать внутри ветки)\n"
            "/unbind — отвязать ветку"
        )
    await m.answer(text)


@dp.message(Command("stop"), F.chat.type == ChatType.PRIVATE)
async def cmd_stop(m: Message) -> None:
    store.remove_subscriber(m.chat.id)
    await m.answer("Отписан.")


@dp.message(Command("bind"))
async def cmd_bind(m: Message) -> None:
    """Run inside the target topic — chat and thread ids are read off the message."""
    if not is_admin(m):
        return
    if m.chat.type == ChatType.PRIVATE:
        await m.answer("Отправь /bind внутри нужной ветки группы.")
        return
    # is_topic_message guards the forum case: in a plain group message_thread_id
    # is also set on replies, and binding to one would post into nowhere.
    thread_id = m.message_thread_id or 0 if m.is_topic_message else 0
    title = m.chat.title or str(m.chat.id)
    added = store.add_target(m.chat.id, thread_id, title)
    where = f"ветка {thread_id}" if thread_id else "группа целиком"
    await m.answer(f"{'Привязано' if added else 'Уже привязано'}: {where}.")


@dp.message(Command("unbind"))
async def cmd_unbind(m: Message) -> None:
    if not is_admin(m) or m.chat.type == ChatType.PRIVATE:
        return
    removed = store.remove_target(m.chat.id, m.message_thread_id or 0 if m.is_topic_message else 0)
    await m.answer("Отвязано." if removed else "Эта ветка не была привязана.")


@dp.message(Command("add"))
async def cmd_add(m: Message, command: CommandObject) -> None:
    if not is_admin(m):
        return
    if not command.args:
        await m.answer(
            "Использование: /add @channel — юзернейм, t.me-ссылка "
            "или приватный инвайт t.me/+hash"
        )
        return
    await m.answer(await add_source(command.args.strip()))


@dp.message(Command("remove"))
async def cmd_remove(m: Message, command: CommandObject) -> None:
    if not is_admin(m):
        return
    if not command.args:
        await m.answer("Использование: /remove @channel — или id источника из /list")
        return
    await m.answer(await drop_source(command.args.strip()))


@dp.message(Command("stats"))
async def cmd_stats(m: Message, command: CommandObject) -> None:
    if not is_admin(m):
        return
    days = 1
    if command.args:
        try:
            days = max(1, min(90, int(command.args.split()[0])))
        except ValueError:
            await m.answer("Использование: /stats [дней], например /stats 7")
            return
    first, last = store.day(-(days - 1)), store.day()
    header = "Статистика за сегодня" if days == 1 else f"Статистика за {days} дн."
    blocks = render_stats(header, store.stats_between(first, last), source_titles(),
                          store.order_payloads(first, last))
    await _send_rich(m.chat.id, m.message_thread_id or 0, blocks)


@dp.message(Command("list"))
async def cmd_list(m: Message) -> None:
    if not is_admin(m):
        return
    # What is worth saying about a feed is the source adapter's call: only it
    # knows whether "live" or an access hash mean anything on its platform.
    described = describe_sources()
    # Counted from the feeds, not from the lines: a source is free to print a
    # header or a footnote of its own.
    lines = [f"<b>Источники ({len(source_titles())})</b>"]
    lines += described or ["— пусто"]

    targets = store.list_targets()
    lines.append(f"\n<b>Ветки ({len(targets)})</b>")
    lines += [
        f"• {html.escape(t['title'] or str(t['chat_id']))}"
        + (f" / thread {t['thread_id']}" if t["thread_id"] else "")
        for t in targets
    ] or ["— пусто"]

    lines.append(f"\n<b>Личные подписки:</b> {len(store.list_subscribers())}")
    lines += sources_legend()
    lines.append("Удалить источник: /remove с его id или @username.")
    await m.answer("\n".join(lines), link_preview_options=NO_PREVIEW)
