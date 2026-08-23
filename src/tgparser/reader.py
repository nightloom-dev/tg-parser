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
from telethon.errors import FloodWaitError, RPCError, UserAlreadyParticipantError
from telethon.sessions import StringSession
from telethon.tl import types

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
    db.bump(source["tg_id"], "seen")
    await queue.put({
        "text": text,
        "context": context,
        "link": link_for(source["tg_id"], source["username"], msg.id),
        "sender": _sender_handle(msg),
        "chat": source["title"],
        "tg_id": source["tg_id"],
    })


def _peer(source: sqlite3.Row):
    """Rebuild an InputPeer from what the sources table stores.

    Passing a bare id makes Telethon look the access_hash up in its session
    entity cache, which is empty on every restart (see db.SCHEMA). Building the
    peer from the stored hash costs no RPC and works for private chats too.
    """
    peer_id, kind = utils.resolve_id(source["tg_id"])
    if kind is types.PeerChat:
        return types.InputPeerChat(peer_id)  # basic groups carry no access_hash
    access_hash = source["access_hash"]
    if access_hash is None:
        # Pre-migration row: a username still resolves, a bare id may not.
        return source["username"] or source["tg_id"]
    cls = types.InputPeerUser if kind is types.PeerUser else types.InputPeerChannel
    return cls(peer_id, access_hash)


async def _catch_up(source: sqlite3.Row, limit: int = 100) -> None:
    """Fetch everything above the cursor, oldest first."""
    try:
        async for msg in client.iter_messages(
            _peer(source), min_id=source["cursor"], reverse=True, limit=limit
        ):
            await _offer(source, msg)
    except FloodWaitError as exc:
        log.warning("flood wait %ss on %s", exc.seconds, source["title"])
        await asyncio.sleep(exc.seconds + 5)
    except ValueError:
        # Unresolvable peer. Not an RPCError, so without this it escapes the
        # gather in main() and one dead source takes the whole process down.
        log.error(
            "cannot resolve %s (%s) — re-add it with /add to store its access_hash",
            source["title"], source["tg_id"],
        )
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

def _parse_ref(ref: str) -> tuple[str, str]:
    """('invite', hash) for a private invite link, ('ref', username-or-id) otherwise."""
    r = ref.strip()
    for prefix in ("https://", "http://", "t.me/", "telegram.me/", "@"):
        r = r.removeprefix(prefix)
    r = r.strip("/")
    if r.startswith("+"):
        return "invite", r.removeprefix("+")
    if r.startswith("joinchat/"):
        return "invite", r.removeprefix("joinchat/")
    return "ref", r


def _find_local(ref: str) -> sqlite3.Row | None:
    """Match an already-monitored source without touching the network."""
    _, value = _parse_ref(ref)
    value = value.lower()
    for source in db.list_sources():
        if value in (str(source["tg_id"]), (source["username"] or "").lower(),
                     source["title"].lower()):
            return source
    return None


def _join_limit_msg(title: str) -> str:
    return (
        f"«{title}» читается только изнутри, а лимит вступлений на сегодня "
        f"исчерпан ({cfg.max_joins_per_day}/день). Добавь завтра — "
        f"пачка вступлений подряд и есть то, за что банят аккаунт."
    )


async def _register(entity, mode: str, latest) -> str:
    tg_id = utils.get_peer_id(entity)
    title = utils.get_display_name(entity) or str(tg_id)
    access_hash = getattr(entity, "access_hash", None)
    if not db.add_source(tg_id, title, getattr(entity, "username", None), mode, access_hash):
        # Already known, but possibly from before the hash was stored: re-adding
        # is the documented way to repair an unresolvable source.
        if access_hash is not None:
            db.set_access_hash(tg_id, access_hash)
        return f"«{title}» уже в списке."
    # Start from now, so adding a source does not replay its whole history.
    db.set_cursor(tg_id, latest[0].id if latest else 0)
    return f"Добавлен «{title}» ({'вступил, live' if mode == 'live' else 'опрос истории'})."


async def _add_by_invite(invite_hash: str) -> str:
    """Private invite link: readable only from inside, so it always means joining."""
    try:
        info = await client(functions.messages.CheckChatInviteRequest(invite_hash))
    except RPCError as exc:
        return f"Инвайт недействителен: {type(exc).__name__}"

    # A peek is temporary read access, not membership: it expires mid-run and would
    # leave a source that silently stops producing, so treat it as "not joined yet".
    entity = None if isinstance(info, types.ChatInvitePeek) else getattr(info, "chat", None)

    if entity is None:
        # Only an actual join costs quota — being in the chat already is free.
        if db.joins_today() >= cfg.max_joins_per_day:
            return _join_limit_msg(getattr(info, "title", None) or "чат по инвайту")
        try:
            updates = await client(functions.messages.ImportChatInviteRequest(invite_hash))
            entity = updates.chats[0] if updates.chats else None
        except UserAlreadyParticipantError:
            info = await client(functions.messages.CheckChatInviteRequest(invite_hash))
            entity = getattr(info, "chat", None)
        except RPCError as exc:
            return f"Не удалось вступить: {type(exc).__name__}"

    if entity is None:
        return "Инвайт принят, но чат получить не удалось. Попробуй ещё раз."

    try:
        latest = await client.get_messages(entity, limit=1)
    except RPCError as exc:
        return f"Вступил, но читать не выходит: {type(exc).__name__}"
    return await _register(entity, "live", latest)


async def add(ref: str) -> str:
    kind, value = _parse_ref(ref)
    if kind == "invite":
        return await _add_by_invite(value)

    try:
        entity = await client.get_entity(value)
    except (ValueError, RPCError) as exc:
        return f"Не удалось найти «{value}»: {type(exc).__name__}"
    title = utils.get_display_name(entity) or value

    # Readable without joining? Then never join — that is the whole point.
    try:
        latest = await client.get_messages(entity, limit=1)
        mode = "poll"
    except RPCError:
        if db.joins_today() >= cfg.max_joins_per_day:
            return _join_limit_msg(title)
        try:
            await client(functions.channels.JoinChannelRequest(entity))
            latest = await client.get_messages(entity, limit=1)
            mode = "live"
        except RPCError as exc:
            return f"Нет доступа к «{title}»: {type(exc).__name__}"

    return await _register(entity, mode, latest)


async def drop(ref: str) -> str:
    # Local first: a chat that was deleted, or that kicked the account, can no
    # longer be resolved — and that is exactly when removing it matters most.
    if source := _find_local(ref):
        db.remove_source(source["tg_id"])
        # The account stays in the chat: leaving en masse is its own ban signal.
        return f"Удалён «{source['title']}»."

    kind, value = _parse_ref(ref)
    if kind == "invite":
        return "Инвайт-ссылку не сопоставить с источником. Возьми id из /list."
    try:
        tg_id = utils.get_peer_id(await client.get_entity(value))
    except (ValueError, RPCError):
        return f"Не удалось найти «{value}»."
    return "Удалён из списка." if db.remove_source(tg_id) else "Такого источника нет."
