"""MTProto side: reads the monitored chats with a user account.

Two modes per source, decided empirically when it is added:
  * poll — the chat is publicly readable, so history is fetched on a timer and
    the account never joins. Lower ban risk, ~POLL_INTERVAL latency.
  * live — reading requires membership, so the account joins and consumes the
    update stream. A periodic sweep still runs on top to cover disconnects.
"""

import asyncio
import logging
import sqlite3
from collections import defaultdict, deque

from telethon import TelegramClient, events, functions, utils
from telethon.errors import FloodWaitError, RPCError
from telethon.sessions import StringSession

from . import db
from .config import cfg

log = logging.getLogger(__name__)

# Built by init() rather than at import, so offline tooling (tests, the replay
# harness) can import this module without Telegram credentials.
client: TelegramClient = None  # type: ignore[assignment]


def init() -> TelegramClient:
    global client
    if client is None:
        client = TelegramClient(
            StringSession(cfg.session) if cfg.session else StringSession(),
            cfg.api_id,
            cfg.api_hash,
            flood_sleep_threshold=120,
        )
        client.add_event_handler(_on_new, events.NewMessage())
    return client

# chat_id -> recent message texts, oldest first. Feeds the stage-2 context window.
_context: dict[int, deque[str]] = defaultdict(lambda: deque(maxlen=cfg.context_size + 1))

queue: asyncio.Queue = asyncio.Queue(maxsize=2000)


def link_for(chat_id: int, username: str | None, msg_id: int) -> str:
    if username:
        return f"https://t.me/{username}/{msg_id}"
    return f"https://t.me/c/{str(chat_id).removeprefix('-100')}/{msg_id}"


def _sender_handle(msg) -> str | None:
    sender = getattr(msg, "sender", None)
    if sender is None:
        return None
    if getattr(sender, "username", None):
        return "@" + sender.username
    name = utils.get_display_name(sender)
    return name or None


async def _offer(source: sqlite3.Row, msg) -> None:
    """Push one message into the pipeline, unless it was already handled."""
    text = (msg.raw_text or "").strip()
    if not text:
        return
    ctx = _context[source["tg_id"]]
    context = list(ctx)
    ctx.append(text)

    if not db.claim(source["tg_id"], msg.id):
        return
    db.set_cursor(source["tg_id"], msg.id)
    await queue.put({
        "text": text,
        "context": context,
        "link": link_for(source["tg_id"], source["username"], msg.id),
        "sender": _sender_handle(msg),
        "chat": source["title"],
    })


async def _catch_up(source: sqlite3.Row, limit: int = 100) -> None:
    """Fetch everything above the cursor, oldest first."""
    try:
        async for msg in client.iter_messages(
            source["tg_id"], min_id=source["cursor"], reverse=True, limit=limit
        ):
            await _offer(source, msg)
    except FloodWaitError as exc:
        log.warning("flood wait %ss on %s", exc.seconds, source["title"])
        await asyncio.sleep(exc.seconds + 5)
    except RPCError:
        log.exception("catch-up failed for %s", source["title"])


async def poll_loop() -> None:
    """Round-robin over poll-mode sources, pacing requests across the interval."""
    while True:
        sources = [s for s in db.list_sources() if s["mode"] == "poll"]
        if not sources:
            await asyncio.sleep(cfg.poll_interval)
            continue
        gap = max(1.0, cfg.poll_interval / len(sources))
        for source in sources:
            await _catch_up(source)
            await asyncio.sleep(gap)


async def sweep_loop() -> None:
    """Safety net for live sources: covers restarts, drops and missed updates."""
    while True:
        await asyncio.sleep(cfg.sweep_interval)
        for source in db.list_sources():
            if source["mode"] == "live":
                await _catch_up(source, limit=50)
                await asyncio.sleep(1)
        db.prune_seen()


async def _on_new(event) -> None:
    for source in db.list_sources():
        if source["tg_id"] == event.chat_id and source["mode"] == "live":
            await _offer(source, event.message)
            return


# --- source management, called from bot commands -----------------------------

async def add(ref: str) -> str:
    ref = ref.removeprefix("https://").removeprefix("t.me/").removeprefix("@")
    try:
        entity = await client.get_entity(ref)
    except (ValueError, RPCError) as exc:
        return f"Не удалось найти «{ref}»: {type(exc).__name__}"

    tg_id = utils.get_peer_id(entity)
    username = getattr(entity, "username", None)
    title = utils.get_display_name(entity) or str(tg_id)

    # Readable without joining? Then never join — that is the whole point.
    try:
        latest = await client.get_messages(entity, limit=1)
        mode = "poll"
    except RPCError:
        if db.joins_today() >= cfg.max_joins_per_day:
            return (
                f"«{title}» читается только изнутри, а лимит вступлений на сегодня "
                f"исчерпан ({cfg.max_joins_per_day}/день). Добавь завтра — "
                f"пачка вступлений подряд и есть то, за что банят аккаунт."
            )
        try:
            await client(functions.channels.JoinChannelRequest(entity))
            latest = await client.get_messages(entity, limit=1)
            mode = "live"
        except RPCError as exc:
            return f"Нет доступа к «{title}»: {type(exc).__name__}"

    if not db.add_source(tg_id, title, username, mode):
        return f"«{title}» уже в списке."
    # Start from now, so adding a source does not replay its whole history.
    db.set_cursor(tg_id, latest[0].id if latest else 0)
    return f"Добавлен «{title}» ({'вступил, live' if mode == 'live' else 'опрос истории'})."


async def drop(ref: str) -> str:
    ref = ref.removeprefix("https://").removeprefix("t.me/").removeprefix("@")
    try:
        tg_id = utils.get_peer_id(await client.get_entity(ref))
    except (ValueError, RPCError):
        return f"Не удалось найти «{ref}»."
    # The account stays in the chat: leaving en masse is its own ban signal.
    return "Удалён из списка." if db.remove_source(tg_id) else "Такого источника нет."
