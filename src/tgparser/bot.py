"""Bot side: management commands and notification delivery.

Delivery fans out to two kinds of destination, rendered identically:
  * group topics registered with /bind (chat_id + message_thread_id)
  * direct chats of users who ran /start
"""

import asyncio
import html
import logging
from collections import Counter
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatType, ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import Command, CommandObject
from aiogram.types import LinkPreviewOptions, Message

from . import config, db
from .config import cfg

log = logging.getLogger(__name__)

bot = Bot(cfg.bot_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)

# Set by main(): resolves a chat reference and subscribes the reader to it.
add_source: Callable[[str], Awaitable[str]]
drop_source: Callable[[str], Awaitable[str]]


def is_admin(m: Message) -> bool:
    return bool(m.from_user and m.from_user.id in cfg.admins)


# --- rendering ---------------------------------------------------------------

def render(payload: dict, links: list[str]) -> str:
    e = lambda v: html.escape(str(v))  # noqa: E731
    lines = [f"<b>{e(payload.get('role') or 'Заказ')}</b>"]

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


def render_stats(
    header: str, data: dict[int, dict[str, int]], titles: dict[int, str], payloads: list[dict]
) -> str:
    """One report shared by /stats and the daily recap."""
    if not data:
        return f"{header}\n\nНи одного сообщения за период."

    def total(kind: str) -> int:
        return sum(c.get(kind, 0) for c in data.values())

    lines = [
        header,
        "",
        f"📥 {total('seen')} сообщ · 🪶 {total('cheap')} → {total('passed')}"
        f" · 🧠 {total('smart')} · 📦 {total('orders')}"
        + (f" · 🔁 {total('dupes')}" if total("dupes") else ""),
        "",
    ]

    # Sources that produced orders first — that is the number that decides
    # whether a chat is worth keeping on the list.
    ranked = sorted(
        data.items(), key=lambda kv: (-kv[1].get("orders", 0), -kv[1].get("seen", 0))
    )
    for tg_id, c in ranked:
        lines.append(f"• <b>{html.escape(titles.get(tg_id) or str(tg_id))}</b>")
        lines.append(
            f"  📥 {c.get('seen', 0)} · 🪶 {c.get('cheap', 0)} → {c.get('passed', 0)}"
            f" · 🧠 {c.get('smart', 0)} · 📦 {c.get('orders', 0)}"
            + (f" · 🔁 {c['dupes']}" if c.get("dupes") else "")
        )

    stacks = Counter(
        tech.strip().lower()
        for p in payloads
        for tech in (p.get("stack") or [])
        if isinstance(tech, str) and tech.strip()
    )
    if top := stacks.most_common(5):
        lines.append("")
        lines.append("🧩 " + " · ".join(f"{html.escape(t)} {n}" for t, n in top))

    lines.append("")
    lines.append("📥 прочитано · 🪶 дешёвая (всего → прошло) · 🧠 дорогая · 📦 заказы · 🔁 дубли")
    return _clip(lines)


# --- delivery ----------------------------------------------------------------

def _destinations() -> list[tuple[int, int]]:
    """(chat_id, thread_id) pairs. thread_id 0 means no topic."""
    dests = [(t["chat_id"], t["thread_id"]) for t in db.list_targets()]
    dests += [(uid, 0) for uid in db.list_subscribers()]
    return dests


async def _send(chat_id: int, thread_id: int, text: str) -> Message | None:
    try:
        return await bot.send_message(
            chat_id, text,
            message_thread_id=thread_id or None,
            link_preview_options=NO_PREVIEW,
        )
    except TelegramRetryAfter as exc:
        await asyncio.sleep(exc.retry_after + 1)
        return await _send(chat_id, thread_id, text)
    except TelegramForbiddenError:
        # Blocked, kicked, or the topic was deleted: stop trying forever.
        log.warning("dropping unreachable destination %s/%s", chat_id, thread_id)
        db.remove_target(chat_id, thread_id)
        db.remove_subscriber(chat_id)
    except TelegramBadRequest:
        log.exception("send failed for %s/%s", chat_id, thread_id)
    return None


async def deliver(order_id: int, payload: dict, links: list[str]) -> None:
    text = render(payload, links)
    if cfg.dry_run:
        log.info("[dry-run] would send order %s:\n%s\n", order_id, text)
        return
    for chat_id, thread_id in _destinations():
        msg = await _send(chat_id, thread_id, text)
        if msg:
            db.record_delivery(order_id, chat_id, thread_id, msg.message_id)


async def refresh(order_id: int, payload: dict, links: list[str]) -> None:
    """A repost showed up: rewrite the already-sent notification in place."""
    text = render(payload, links)
    if cfg.dry_run:
        log.info("[dry-run] would edit order %s to %d links:\n%s\n", order_id, len(links), text)
        return
    for d in db.list_deliveries(order_id):
        try:
            await bot.edit_message_text(
                text, chat_id=d["chat_id"], message_id=d["message_id"],
                link_preview_options=NO_PREVIEW,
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
            yesterday = db.day(-1)
            # A restart inside the recap hour must not send it twice.
            if not db.claim_recap(yesterday):
                continue
            text = render_stats(
                f"<b>Итоги за {yesterday}</b>",
                db.stats_between(yesterday, yesterday),
                db.source_titles(),
                db.order_payloads(yesterday, yesterday),
            )
            if cfg.dry_run:
                log.info("[dry-run] would send recap:\n%s\n", text)
                continue
            for user_id in db.list_subscribers():
                await _send(user_id, 0, text)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("recap failed")


# --- commands ----------------------------------------------------------------

@dp.message(Command("start"), F.chat.type == ChatType.PRIVATE)
async def cmd_start(m: Message) -> None:
    db.add_subscriber(m.chat.id)
    text = (
        "Подписка на заказы включена. ✅\n\n"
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
    db.remove_subscriber(m.chat.id)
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
    added = db.add_target(m.chat.id, thread_id, title)
    where = f"ветка {thread_id}" if thread_id else "группа целиком"
    await m.answer(f"{'Привязано' if added else 'Уже привязано'}: {where}.")


@dp.message(Command("unbind"))
async def cmd_unbind(m: Message) -> None:
    if not is_admin(m) or m.chat.type == ChatType.PRIVATE:
        return
    removed = db.remove_target(m.chat.id, m.message_thread_id or 0 if m.is_topic_message else 0)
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
    first, last = db.day(-(days - 1)), db.day()
    header = "<b>Статистика за сегодня</b>" if days == 1 else f"<b>Статистика за {days} дн.</b>"
    await m.answer(
        render_stats(header, db.stats_between(first, last), db.source_titles(),
                     db.order_payloads(first, last)),
        link_preview_options=NO_PREVIEW,
    )


@dp.message(Command("list"))
async def cmd_list(m: Message) -> None:
    if not is_admin(m):
        return
    sources = db.list_sources()
    lines = [f"<b>Источники ({len(sources)})</b>"]
    lines += [
        f"{'🔴' if s['mode'] == 'live' else '🔵'} {html.escape(s['title'])}"
        f"{' @' + s['username'] if s['username'] else ''}"
        f"{'' if s['access_hash'] is not None else ' ⚠️'}"
        f" · <code>{s['tg_id']}</code>"
        for s in sources
    ] or ["— пусто"]

    targets = db.list_targets()
    lines.append(f"\n<b>Ветки ({len(targets)})</b>")
    lines += [
        f"• {html.escape(t['title'] or str(t['chat_id']))}"
        + (f" / thread {t['thread_id']}" if t["thread_id"] else "")
        for t in targets
    ] or ["— пусто"]

    lines.append(f"\n<b>Личные подписки:</b> {len(db.list_subscribers())}")
    lines.append("\n🔴 live (аккаунт вступил) · 🔵 опрос истории")
    lines.append("⚠️ — нет access_hash, переподключи через /add")
    lines.append("Удалить источник: /remove с его id или @username.")
    await m.answer("\n".join(lines), link_preview_options=NO_PREVIEW)
