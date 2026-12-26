"""MTProto side: reads the monitored chats with a user account.

Two modes per source, decided empirically when it is added:
  * poll — the chat is publicly readable, so history is fetched on a timer and
    the account never joins. Lower ban risk, ~POLL_INTERVAL latency.
  * live — reading requires membership, so the account joins and consumes the
    update stream. A periodic sweep still runs on top to cover disconnects.

The reading logic is the one this project was built around and is carried over
unchanged; what is new is only the shape it hands over — a core.models.Post
instead of a dict, through the sink, which is also where the claim ledger is
written now.
"""

import asyncio
import html
import logging
import os
import sqlite3
import time
from collections import defaultdict, deque

from telethon import TelegramClient, events, functions, utils
from telethon.errors import (
    AuthKeyError,
    FloodWaitError,
    FrozenMethodInvalidError,
    RPCError,
    UnauthorizedError,
    UserAlreadyParticipantError,
)
from telethon.sessions import StringSession
from telethon.tl import types

from ...core import notify, pipeline, registry, store
from ...core.config import cfg
from ...core.models import Post
from ...core.registry import Sink
from . import store as tg_store

log = logging.getLogger(__name__)

NAME = "telegram"

# --- Telegram-only settings --------------------------------------------------
API_ID = int(os.environ.get("TG_API_ID") or 0)
API_HASH = os.environ.get("TG_API_HASH", "")
# Generated once locally with scripts/login.py; VPS never sees a phone prompt.
SESSION = os.environ.get("TG_SESSION", "")
POLL_INTERVAL = int(os.environ.get("POLL_INTERVAL", "75"))
SWEEP_INTERVAL = int(os.environ.get("SWEEP_INTERVAL", "180"))
# Between the pages of a live chat's backlog (_backlog), as between the
# chats of a sweep: a long one is many requests in a row.
BACKLOG_PAUSE = 1.0
# Messages a sweep reads of a live chat in one request; it pages on while one
# comes back full.
SWEEP_PAGE = 50
# Messages of a chat just added read for the country they give away: where one
# in fifty does, five people who did take a few hundred.
HISTORY = 1000
# Mass-joining in a short window is the classic spam signature. Sources that
# are publicly readable never count against this — they are not joined.
MAX_JOINS_PER_DAY = int(os.environ.get("MAX_JOINS_PER_DAY", "3"))
# Seconds a stop — /off, or the process stopping — waits for the client to
# disconnect. Not a setting: under the unit's TimeoutStopSec, and a clean
# disconnect takes well under one.
DISCONNECT_TIMEOUT = 10.0
# Reads of one chat that may fail in a row before the admins are told: one is
# a blip, three is a chat that is gone. Not a setting: four minutes for a
# polled chat, nine for a live one, and nothing to tune about it.
CHAT_ALERT_AFTER = 3
# What a failed read of a chat most likely means, by the error's class, in the
# admins' words. One not here is named by its class alone.
_HINTS = {
    "ChannelPrivateError": "аккаунт выгнали или забанили, или чат закрыли",
    "ChannelInvalidError": "чата больше нет",
    "ChatIdInvalidError": "чата больше нет",
    "PeerIdInvalidError": "чата больше нет",
    "ChatForbiddenError": "аккаунту закрыт доступ",
    "ValueError": "не найти без access_hash, переподключи через /add",
}


class AccountDown(Exception):
    """The reader account itself cannot read, whichever chat it asks.

    Not one chat's trouble, so not counted against each of them: the run
    ends with it and the supervisor reports it — in the alert and in /status,
    by its words, which say what happened and what fixes it.
    """


def _account_down(exc: BaseException | None) -> AccountDown:
    """The words for an error of the account's; None for the 401 get_me() hides."""
    name = type(exc).__name__ if exc is not None else "401"
    if isinstance(exc, FrozenMethodInvalidError):
        return AccountDown(
            f"аккаунт-читатель заморожен Telegram ({name}): не читается ни один чат. "
            "Обжаловать - через @SpamBot с этого аккаунта; иначе нужен другой "
            "аккаунт и новая сессия через scripts/login.py."
        )
    if isinstance(exc, AuthKeyError):
        return AccountDown(
            f"Telegram отозвал сессию TG_SESSION ({name}): её открыли в двух местах "
            "сразу. Останови второй процесс на ней; новая сессия - scripts/login.py, "
            "в TG_SESSION в .env и перезапуск."
        )
    return AccountDown(
        f"Telegram не принимает сессию TG_SESSION ({name}): из неё вышли "
        "(«Завершить другие сеансы»), её отозвали или аккаунт забанен. Новая "
        "сессия - scripts/login.py, в TG_SESSION в .env и перезапуск."
    )


def source_key(tg_id: int) -> str:
    """The `Post.source` of one chat. Also the key its statistics are kept under."""
    return f"{NAME}:{tg_id}"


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


def _sender_id(source: sqlite3.Row, msg) -> str | None:
    """Who to block for this message: the sender's peer id, which outlives a
    new name or username. None when the sender is the chat itself — a
    channel's own posts, an anonymous admin — since blocking that is /remove."""
    sender = getattr(msg, "sender_id", None)
    if not sender or sender == source["tg_id"]:
        return None
    return str(sender)


# Telegram numbers accounts as they are made, so the number tells the newest.
# ponytail: a fixed line; move it up once most people in the chats are past it.
NEW_ACCOUNT = 8_000_000_000


def _account(msg) -> tuple[str, ...] | None:
    """Post.account: what the message says of its sender, with no request of
    its own. None for a channel or a group that posts as itself: nobody is
    behind it to be told from a bot."""
    sender = getattr(msg, "sender", None)
    if not isinstance(sender, types.User):
        return None
    if sender.bot:
        return ("program",)
    signs = []
    if not (sender.username or sender.usernames):
        signs.append("nameless")
    if sender.id >= NEW_ACCOUNT:
        signs.append("new")
    return tuple(signs)


def _peer(source: sqlite3.Row):
    """Rebuild an InputPeer from what the sources table stores.

    Passing a bare id makes Telethon look the access_hash up in its session
    entity cache, which is empty on every restart (see store.SCHEMA). Building
    the peer from the stored hash costs no RPC and works for private chats too.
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
    for source in tg_store.list_sources():
        if value in (str(source["tg_id"]), (source["username"] or "").lower(),
                     source["title"].lower()):
            return source
    return None


def _join_limit_msg(title: str) -> str:
    return (
        f"«{title}» читается только изнутри, а лимит вступлений на сегодня "
        f"исчерпан ({MAX_JOINS_PER_DAY}/день). Добавь завтра - "
        f"пачка вступлений подряд и есть то, за что банят аккаунт."
    )


class TelegramSource:
    """One user account, reading every chat in the `sources` table."""

    name = NAME

    def __init__(self) -> None:
        self._client: TelegramClient | None = None
        self._sink: Sink | None = None
        # chat_id -> recent message texts, oldest first. Feeds the stage-2
        # context window.
        self._context: dict[int, deque[str]] = defaultdict(
            lambda: deque(maxlen=cfg.context_size + 1)
        )
        # chat_id -> the newest message id in that window.
        self._in_context: dict[int, int] = {}
        # The live chats not yet read up to now in this run (_backlog): their
        # updates wait until they are, see _on_new.
        self._behind: set[int] = set()
        # The titles of chats the admins were told could not be read and that
        # read again since, for the next _tell.
        self._back: list[str] = []
        # Those alerts that reached no admin, Telegram down, for a later
        # round (_tell). On the source, which the supervisor keeps across
        # restarts of the reader; a restart of the process forgets them.
        self._owed = notify.Owed()
        # Until when Telegram asked the account to wait (FloodWaitError): a
        # long one stops a loop for its length, which /status says.
        self._flood_until = 0.0

    # --- lifecycle ----------------------------------------------------------

    def validate(self) -> None:
        # Checked against the values this module actually holds, not against the
        # environment as it stands now: everything here is read at import, so
        # validating the live environment could pass while the client runs on
        # empty credentials.
        for name, value in (
            ("TG_API_ID", API_ID), ("TG_API_HASH", API_HASH), ("TG_SESSION", SESSION)
        ):
            if not value:
                raise SystemExit(f"missing required env var: {name}")

    @property
    def client(self) -> TelegramClient:
        """Built on first use rather than at import, so offline tooling (tests,
        the replay harness) can import this module without credentials."""
        if self._client is None:
            self._client = TelegramClient(
                StringSession(SESSION) if SESSION else StringSession(),
                API_ID,
                API_HASH,
                flood_sleep_threshold=120,
            )
            self._client.add_event_handler(self._on_new, events.NewMessage())
        return self._client

    async def run(self, sink: Sink) -> None:
        self._sink = sink
        # Before start(): its updates may come the moment it connects.
        self._behind = {row["tg_id"] for row in tg_store.list_sources() if row["mode"] == "live"}
        client = self.client
        try:
            # Not start(): with a session Telegram no longer accepts, start()
            # is the interactive login, which asks stdin for a phone number.
            # Under systemd that is /dev/null, so the reader died of EOFError
            # every few minutes for ever, and that was all the admins heard.
            if not client.is_connected():
                await client.connect()
            me = await client.get_me()
            if me is None:
                # What get_me() makes of any 401: logged out, revoked, banned.
                raise _account_down(None)
            rows = tg_store.list_sources()
            live = sum(1 for row in rows if row["mode"] == "live")
            log.info(
                "signed in as %s · %d chat(s): %d live, %d polled every %ss, sweep every %ss",
                me.username or me.id, len(rows), live, len(rows) - live,
                POLL_INTERVAL, SWEEP_INTERVAL,
            )
            await self._grown_before()
            # A TaskGroup rather than gather: when one of the three fails the
            # other two are cancelled with it, so the supervisor restarts a
            # clean slate instead of leaving a poll loop running against a dead
            # connection.
            try:
                async with asyncio.TaskGroup() as group:
                    group.create_task(self._until_disconnected())
                    group.create_task(self._backlog())
                    group.create_task(self._poll_loop())
                    group.create_task(self._sweep_loop())
            except* AccountDown as down:
                # Out of its group: the supervisor reports an error by its
                # name and its words, and a group's are "unhandled errors in
                # a TaskGroup".
                raise down.exceptions[0] from None
        finally:
            # However the run ends: cancelled by /off or by the process
            # stopping, or crashed. Left connected, the client would go on
            # taking the live chats' updates into the sink — of a reader that
            # is off, or that waits out a crash's backoff and may be switched
            # off meanwhile. Disconnected, the next run's start() connects it
            # again, and _backlog reads what was posted meanwhile from each
            # chat's cursor.
            await self._disconnect()

    async def _disconnect(self) -> None:
        """Close the connection on the way out, without holding the way out up."""
        if self._client is None or not self._client.is_connected():
            return
        try:
            await asyncio.wait_for(self._client.disconnect(), DISCONNECT_TIMEOUT)
        except Exception:
            # Whatever it is, the stop goes on: the connection is dropped with
            # the process, or reopened by the next start().
            log.warning("could not disconnect cleanly", exc_info=True)

    async def _until_disconnected(self) -> None:
        """Hold the connection, and make a clean disconnect an error.

        A TaskGroup only cancels its siblings when a child *raises*. Left as a
        bare await, a client that disconnects tidily — anything that calls
        client.disconnect() — would return normally and leave the poll and
        sweep loops running forever against a dead connection.
        """
        try:
            await self.client.run_until_disconnected()
        except (UnauthorizedError, AuthKeyError) as exc:
            # A session revoked mid-run meets the update loop first, which
            # disconnects and hands the 401 over here.
            raise _account_down(exc) from exc
        raise ConnectionError("telegram client disconnected")

    def titles(self) -> dict[str, str]:
        return {source_key(s["tg_id"]): s["title"] for s in tg_store.list_sources()}

    def describe(self) -> list[str]:
        """The /list block for these chats. HTML, already escaped."""
        # ⚡ rather than 🔴 for live: red is "down" everywhere else in the bot.
        # ⚠️ and ⛔ first, where a mark is looked for, not after the username.
        lines = []
        for s in tg_store.list_sources():
            failing = s["fails"] >= CHAT_ALERT_AFTER
            mark = "⛔ " if failing else ("" if s["access_hash"] is not None else "⚠️ ")
            line = (f"{mark}{'⚡' if s['mode'] == 'live' else '🕓'} {html.escape(s['title'])}"
                    f"{' @' + s['username'] if s['username'] else ''}"
                    f" · <code>{s['tg_id']}</code>")
            if failing:
                line += f" · не читается: {html.escape(s['error'] or '?')}"
            lines.append(line)
        return lines

    def legend(self) -> list[str]:
        return [
            "⚡ live (аккаунт вступил) · 🕓 опрос истории",
            "⚠️ - нет access_hash, переподключи через /add",
            "⛔ - не читается, причина в строке: верни аккаунт в чат или убери его",
            "/add @чат - добавить, /remove с id, @username или названием - убрать",
        ]

    def vitals(self) -> list[str]:
        """Under telegram's line in /status: the chats that cannot be read, a
        flood wait under way, and today's failed reads."""
        rows = tg_store.list_sources()
        now = time.time()
        warnings = []
        if (left := self._flood_until - now) > 0:
            warnings.append(f"⚠️ Telegram велел подождать (FloodWait): чтение стоит ещё "
                            f"{registry.span(left)}")
        failing = [s for s in rows if s["fails"] >= CHAT_ALERT_AFTER]
        for s in failing[:10]:
            warnings.append(
                f"⚠️ не читается {html.escape(s['title'])} <code>{s['tg_id']}</code>: "
                f"{html.escape(s['error'] or '?')}, "
                f"{registry.span(now - (s['failing_since'] or now))}"
            )
        if len(failing) > 10:
            warnings.append(f"⚠️ и ещё не читаются: {len(failing) - 10}, все в /list")
        today = store.day()
        ops = store.platform_stats(today, today).get(NAME, {})
        errors = " · ".join(
            f"{kind[4:]}×{n}" for kind, n in sorted(ops.items()) if kind.startswith("err:")
        )
        live = sum(1 for s in rows if s["mode"] == "live")
        line = f"чатов {len(rows)}: ⚡ {live} · 🕓 {len(rows) - live}"
        if errors:
            line += f" · ошибок чтения сегодня: {html.escape(errors)}"
        return [*warnings, line]

    # --- reading ------------------------------------------------------------

    async def _offer(self, source: sqlite3.Row, msg, update: bool = False) -> bool:
        """Push one message into the pipeline. True when the core had not seen it.

        The answer is what the poll and sweep rounds count: without it the only
        thing this adapter said about a cycle was nothing at all.

        A message from an update is handed over and the cursor left where it
        is: the cursor is how far the chat's history has been read through,
        and only a read of the history knows that. Moved by every update, it
        passed a message whose handler failed or whose update never came, and
        the sweep, reading from the cursor, never read it. The sweep reads
        what the updates handed over again, and the claim ledger drops it.
        """
        text = (msg.raw_text or "").strip()
        if not text:
            if getattr(msg, "media", None) is not None:
                self._skipped(source, msg)
            # Nothing to read, and nothing to read again, so behind the cursor
            # with it. Left in front, a hundred pictures or join notices in a
            # row — one poll's worth — held the cursor where it was for good,
            # and every message after them went unread.
            if not update:
                tg_store.set_cursor(source["tg_id"], msg.id)
            return False
        ctx = self._context[source["tg_id"]]
        context = tuple(ctx)
        # Once a message: the sweep reads again what the updates handed over,
        # and twice in the window, it would crowd out what came before.
        if msg.id > self._in_context.get(source["tg_id"], 0):
            ctx.append(text)
            self._in_context[source["tg_id"]] = msg.id

        if self._sink is None:
            raise RuntimeError("_offer called before run() wired up the sink")
        post = Post(
            source=source_key(source["tg_id"]),
            external_id=str(msg.id),
            text=text,
            url=link_for(source["tg_id"], source["username"], msg.id),
            author=_sender_handle(msg),
            author_id=_sender_id(source, msg),
            account=_account(msg),
            created_at=int(msg.date.timestamp()) if getattr(msg, "date", None) else 0,
            context=context,
            raw={
                "chat_id": source["tg_id"],
                "chat_title": source["title"],
                "message_id": msg.id,
            },
        )
        fresh = await self._sink(post)
        # Had it already or not, as handled as a message gets: one it had, left
        # in front, and the same run of them could hold the cursor back.
        if not update:
            tg_store.set_cursor(source["tg_id"], msg.id)
        return fresh

    @staticmethod
    def _skipped(source: sqlite3.Row, msg) -> None:
        """A brief sent as a screenshot or a file with no caption: the models
        read text only, so this is where such an order is lost. Journalled, so
        how often that happens is a number, not a guess. An album's caption
        sits on one of its messages; the rest carry the album's id, so the
        journal can tell a captioned album from a bare picture."""
        try:
            note = type(msg.media).__name__
            if grouped := getattr(msg, "grouped_id", None):
                note += f" album:{grouped}"
            post = Post(
                source=source_key(source["tg_id"]),
                external_id=str(msg.id),
                text="",
                url=link_for(source["tg_id"], source["username"], msg.id),
                author=_sender_handle(msg),
                created_at=int(msg.date.timestamp()) if getattr(msg, "date", None) else 0,
            )
        except Exception:
            log.warning("message %s with no text could not be journalled", msg.id, exc_info=True)
            return
        pipeline.skipped(post, "no_text", note)

    async def _catch_up(self, source: sqlite3.Row, limit: int = 100) -> tuple[int, int, bool]:
        """Fetch everything above the cursor, oldest first. (read, new, and
        whether the chat could be read)."""
        read = fresh = 0
        try:
            async for msg in self.client.iter_messages(
                _peer(source), min_id=source["cursor"], reverse=True, limit=limit
            ):
                if isinstance(getattr(msg, "action", None), types.MessageActionChatMigrateTo):
                    # The last word of a basic group that became a supergroup.
                    self._migrated(source, msg)
                    break
                read += 1
                fresh += await self._offer(source, msg)
        except FloodWaitError as exc:
            # The account's, not the chat's. Above flood_sleep_threshold, so
            # minutes at the least: said in /status while it lasts.
            store.bump_platform(NAME, "err:FloodWaitError")
            self._flood_until = time.time() + exc.seconds
            log.warning("flood wait %ss on %s", exc.seconds, source["title"])
            await asyncio.sleep(exc.seconds + 5)
        except (UnauthorizedError, AuthKeyError, FrozenMethodInvalidError) as exc:
            # The account's too, whichever chat asked: every chat would fail
            # the same, and counting it against each says nothing true.
            raise _account_down(exc) from exc
        except (ValueError, RPCError) as exc:
            # ValueError is an unresolvable peer. Not an RPCError, so without
            # this it escapes to the supervisor and one dead chat restarts the
            # whole account.
            self._failed(source, exc)
            return read, fresh, False
        self._read(source)
        return read, fresh, True

    def _failed(self, source: sqlite3.Row, exc: Exception) -> None:
        """Count a failed read of one chat, where /status, /list and _tell see it."""
        name = type(exc).__name__
        store.bump_platform(NAME, f"err:{name}")
        row = tg_store.read_failed(source["tg_id"], name)
        fails = row["fails"] if row is not None else 1
        # A line when it starts and one when it is told, not one a round: a
        # chat that kicked the account fails every poll for good, and a line
        # a poll is the whole /logs buffer in a few hours.
        if fails == 1:
            log.info("cannot read %s (%s): %s: %s", source["title"], source["tg_id"], name, exc)
        elif fails == CHAT_ALERT_AFTER:
            log.warning("%s (%s) failed %d reads in a row (%s): /remove it, or bring the"
                        " account back into it", source["title"], source["tg_id"], fails, name)

    def _read(self, source: sqlite3.Row) -> None:
        """A clean read of one chat: whatever run of failures it had is over."""
        if (was := tg_store.read_ok(source["tg_id"])) is None:
            return
        log.info("%s read again after %d failed read(s)", was["title"], was["fails"])
        if was["alerted"]:
            self._back.append(was["title"])

    @staticmethod
    def _migrated(source: sqlite3.Row, msg) -> None:
        """Follow a basic group to the supergroup it became. Its updates come
        under the new id from then on, and the old one only ever reads this
        notice again; the notice carries the new chat, hash and all."""
        channel_id = msg.action.channel_id
        new_id = utils.get_peer_id(types.PeerChannel(channel_id))
        entity = next((e for e in getattr(msg, "action_entities", None) or []
                       if getattr(e, "id", None) == channel_id), None)
        tg_store.move_source(source["tg_id"], new_id, getattr(entity, "access_hash", None))
        log.info("%s (%s) became a supergroup: read as %s from now on",
                 source["title"], source["tg_id"], new_id)

    async def _grown_before(self) -> None:
        """Basic groups that became supergroups where _migrated never saw it.

        The reader before it read a group's migration notice as an empty
        message and moved the cursor past it, so a group that grew up then
        stayed on the list under its old id, read clean and empty for ever.
        So each start asks Telegram, in one request for every basic group
        listed, which of them moved. One whose notice is behind its cursor
        moves to its supergroup, read from the newest message there: what
        was said since the migration, months of it perhaps, read as new would
        be as many stale cards, so the admins are told what was not read. One
        whose notice is still ahead is left to the read that meets it, which
        reads all of it. A few requests, none with no basic group listed, and
        a flood wait leaves it all for the next start: the account's ban risk
        is not worth hurrying this.
        """
        groups = {utils.resolve_id(row["tg_id"])[0]: row for row in tg_store.list_sources()
                  if utils.resolve_id(row["tg_id"])[1] is types.PeerChat}
        if not groups:
            return
        lines = []
        try:
            answer = await self.client(functions.messages.GetChatsRequest(id=list(groups)))
            for chat in answer.chats:
                row, to = groups.get(getattr(chat, "id", None)), getattr(chat, "migrated_to", None)
                if row is None or not isinstance(to, types.InputChannel):
                    continue
                notice = await self.client.get_messages(types.InputPeerChat(chat.id), limit=1)
                if notice and notice[0].id > row["cursor"]:
                    continue
                new_id = utils.get_peer_id(types.PeerChannel(to.channel_id))
                if any(other["tg_id"] == new_id for other in tg_store.list_sources()):
                    # Read there already: the old row is only dropped.
                    tg_store.move_source(row["tg_id"], new_id, to.access_hash)
                    log.info("%s (%s) became %s, which is on the list already",
                             row["title"], row["tg_id"], new_id)
                    continue
                await asyncio.sleep(BACKLOG_PAUSE)
                newest = await self.client.get_messages(
                    types.InputPeerChannel(to.channel_id, to.access_hash), limit=1)
                newest_id = newest[0].id if newest else 0
                tg_store.move_source(row["tg_id"], new_id, to.access_hash, cursor=newest_id)
                # Its first message is the migration's own notice.
                unread = max(newest_id - 1, 0)
                log.warning("%s (%s) became supergroup %s before it was followed: read from"
                            " its message %s on, about %d before it not read",
                            row["title"], row["tg_id"], new_id, newest_id, unread)
                lines.append(f"«{html.escape(row['title'])}»: теперь <code>{new_id}</code>,"
                             f" не прочитано сообщений: около {unread}")
                await asyncio.sleep(BACKLOG_PAUSE)
        except FloodWaitError as exc:
            # Not waited out, and not shown as one in /status: it is this
            # request's, and the reads go on meanwhile.
            store.bump_platform(NAME, "err:FloodWaitError")
            log.warning("flood wait %ss asking which basic groups became supergroups:"
                        " asked again at the next start", exc.seconds)
        except (UnauthorizedError, AuthKeyError, FrozenMethodInvalidError) as exc:
            raise _account_down(exc) from exc
        except RPCError as exc:
            log.warning("could not ask which basic groups became supergroups (%s): asked again"
                        " at the next start", type(exc).__name__)
        if lines:
            await self._owed.tell(
                ("⚠️ <b>Группа стала супергруппой незамеченной</b>\n" if len(lines) == 1
                 else f"⚠️ <b>Группы стали супергруппами незамеченными: {len(lines)}</b>\n")
                + "\n".join(lines)
                + "\n\nС перехода оттуда ничего не читалось: прежняя версия бота его не"
                " замечала. Теперь читается под новым id с последнего сообщения, а"
                " написанное там до него не прочитано, чтобы не прислать старое как новое."
                " Загляни туда, если там могли быть заказы."
            )

    async def _tell(self) -> None:
        """One alert for the chats that crossed CHAT_ALERT_AFTER since the
        last, and the ones told about that read again. Once each: a chat that
        is gone stays gone, and /status and /list keep saying it. One that
        reaches no admin is kept and tried again with a later round, before
        anything newer (notify.Owed)."""
        news = [s for s in tg_store.failing(CHAT_ALERT_AFTER) if not s["alerted"]]
        back, self._back = self._back, []
        if not news and not back:
            await self._owed.tell()
            return
        # Marked as it is handed to the Owed, which keeps it until an admin
        # got it: marked only once sent, the rounds meanwhile would each have
        # built it again. It used to be dropped when it reached nobody.
        tg_store.mark_alerted([s["tg_id"] for s in news])
        lines = []
        if news:
            lines.append("🚨 <b>Чат не читается</b>" if len(news) == 1
                         else f"🚨 <b>Не читаются чаты: {len(news)}</b>")
            for s in news[:15]:
                hint = _HINTS.get(s["error"] or "")
                lines.append(f"«{html.escape(s['title'])}» <code>{s['tg_id']}</code>: "
                             f"{html.escape(s['error'] or '?')}{' - ' + hint if hint else ''}")
            if len(news) > 15:
                lines.append(f"и ещё {len(news) - 15}, все в /list")
            lines.append(f"\n{CHAT_ALERT_AFTER} попытки подряд, заказы оттуда не идут. Не нужен "
                         "больше - /remove с его id. Что читается: /status")
        if back:
            titles = ", ".join(f"«{html.escape(title)}»" for title in back)
            lines.append(f"✅ Снова читается: {titles}" if len(back) == 1
                         else f"✅ Снова читаются: {titles}")
        await self._owed.tell("\n".join(lines))

    async def _poll_loop(self) -> None:
        """Round-robin over poll-mode sources, pacing requests across the interval."""
        while True:
            sources = [s for s in tg_store.list_sources() if s["mode"] == "poll"]
            if not sources:
                # Connected, with nothing to poll: a live-only deployment is
                # healthy here, and /status would otherwise call it silent.
                registry.beat(NAME)
                await asyncio.sleep(POLL_INTERVAL)
                continue
            gap = max(1.0, POLL_INTERVAL / len(sources))
            read = fresh = failed = 0
            for source in sources:
                got, new, ok = await self._catch_up(source)
                read += got
                fresh += new
                failed += not ok
                await asyncio.sleep(gap)
            await self._tell()
            # A round in which no chat could be read is not a clean cycle, and
            # beating for it kept /status green over a reader reading nothing.
            if failed < len(sources):
                registry.beat(NAME)
            # Only when the round read something. A round is POLL_INTERVAL long,
            # so a line either way is a thousand a day and the ring buffer holds
            # three hundred; "alive but quiet" is what /status is for.
            if read:
                log.info("poll: %d new of %d read across %d chat(s)",
                         fresh, read, len(sources))

    async def _backlog(self) -> None:
        """Each live chat read from its cursor up to now, before its updates
        are taken: what was posted while the reader was stopped — by /off, a
        restart or a crash — is read in full, a page at a time, rather than
        jumped over by the first update after it, which would move the
        cursor past it for good. Until a chat is done, its updates wait
        (_on_new); the history they are in is read here anyway."""
        chats = sorted(self._behind)
        failed = 0
        for tg_id in chats:
            read = 0
            ok = True
            # Until a page reads nothing: one that stops short may have been
            # cut by a flood wait, not by the end of the history.
            while (source := self._live(tg_id)) is not None:
                got, _, ok = await self._catch_up(source)
                read += got
                if not got or not ok:
                    break
                await asyncio.sleep(BACKLOG_PAUSE)
            # Its updates are taken from here on, and move no cursor (_offer):
            # what came while they waited is read from where the backlog ended.
            source = self._live(tg_id)
            self._behind.discard(tg_id)
            if source is not None and ok:
                got, _, ok = await self._catch_up(source)
                read += got
            failed += not ok
            if read:
                log.info("backlog: %d message(s) of %s read since the reader stopped",
                         read, source["title"] if source is not None else tg_id)
        await self._tell()
        if failed < len(chats) or not chats:
            registry.beat(NAME)

    @staticmethod
    def _live(tg_id: int) -> sqlite3.Row | None:
        """The live chat's row as it stands, or None once it is not one."""
        return next((row for row in tg_store.list_sources()
                     if row["tg_id"] == tg_id and row["mode"] == "live"), None)

    async def _sweep_loop(self) -> None:
        """Safety net for live sources: covers restarts, drops and missed updates.

        Updates move no cursor (_offer), so a sweep reads all a chat said
        since the last one, the updates' posts again among it, and pages on
        while a page comes back full: at one page a sweep, a chat busier than
        that fell behind for good."""
        while True:
            await asyncio.sleep(SWEEP_INTERVAL)
            read = fresh = chats = failed = 0
            for source in tg_store.list_sources():
                if source["mode"] == "live":
                    chats += 1
                    while True:
                        got, new, ok = await self._catch_up(source, limit=SWEEP_PAGE)
                        read += got
                        fresh += new
                        await asyncio.sleep(1)
                        if not ok or got < SWEEP_PAGE:
                            break
                        if (source := self._live(source["tg_id"])) is None:
                            break
                    failed += not ok
            await self._tell()
            if failed < chats or not chats:
                registry.beat(NAME)
            # The sweep exists to catch what the update stream dropped, so what
            # it finds is the interesting number: in a healthy run it is zero.
            if fresh:
                log.info("sweep: %d the updates missed, of %d read across %d live chat(s)",
                         fresh, read, chats)

    async def _on_new(self, event) -> None:
        if self._sink is None:
            return  # handler fired before run(); nothing to hand the message to
        for source in tg_store.list_sources():
            if source["tg_id"] == event.chat_id and source["mode"] == "live":
                if source["tg_id"] in self._behind:
                    # Not read up to now yet in this run: _backlog reads it
                    # with the rest, in order, so that each of them goes with
                    # the messages before it as its context.
                    return
                await self._offer(source, event.message, update=True)
                return

    # --- source management, called from bot commands ------------------------

    async def _country(self, entity) -> str:
        """The end of /add's answer: which country the chat is from, by its
        last messages, so that its first order already has one. Adding a chat
        again looks once more."""
        tg_id = utils.get_peer_id(entity)
        try:
            messages = await self.client.get_messages(entity, limit=HISTORY)
        except RPCError as exc:
            log.warning("history of %s not read for its country: %s", tg_id, type(exc).__name__)
            messages = []
        country = await pipeline.learn_country(source_key(tg_id), [
            (_sender_id({"tg_id": tg_id}, m) or str(m.id), m.raw_text or "", None)
            for m in reversed(messages)])
        return (f" Страна: {country}." if country else
                " Страну по его сообщениям не понять. Если заказы там из одной, задай её: "
                f"/geo {source_key(tg_id)} RU")

    async def _register(self, entity, mode: str, latest) -> str:
        tg_id = utils.get_peer_id(entity)
        title = utils.get_display_name(entity) or str(tg_id)
        access_hash = getattr(entity, "access_hash", None)
        if not tg_store.add_source(
            tg_id, title, getattr(entity, "username", None), mode, access_hash
        ):
            # Already known, but possibly from before the hash was stored:
            # re-adding is the documented way to repair an unresolvable source.
            if access_hash is not None:
                tg_store.set_access_hash(tg_id, access_hash)
            log.info("chat %s (%s) is already on the list", title, tg_id)
            return f"«{title}» уже в списке." + await self._country(entity)
        # Start from now, so adding a source does not replay its whole history.
        tg_store.set_cursor(tg_id, latest[0].id if latest else 0)
        log.info("chat added: %s (%s), mode %s", title, tg_id, mode)
        return (f"Добавлен «{title}» ({'вступил, live' if mode == 'live' else 'опрос истории'})."
                + await self._country(entity))

    async def _add_by_invite(self, invite_hash: str) -> str:
        """Private invite link: readable only from inside, so it always means joining."""
        try:
            info = await self.client(functions.messages.CheckChatInviteRequest(invite_hash))
        except RPCError as exc:
            return f"Инвайт недействителен: {type(exc).__name__}"

        # A peek is temporary read access, not membership: it expires mid-run and
        # would leave a source that silently stops producing, so treat it as
        # "not joined yet".
        entity = None if isinstance(info, types.ChatInvitePeek) else getattr(info, "chat", None)

        if entity is None:
            # Only an actual join costs quota — being in the chat already is free.
            title = getattr(info, "title", None) or "чат по инвайту"
            if tg_store.joins_today() >= MAX_JOINS_PER_DAY:
                return _join_limit_msg(title)
            tg_store.joined(title)
            try:
                updates = await self.client(
                    functions.messages.ImportChatInviteRequest(invite_hash)
                )
                entity = updates.chats[0] if updates.chats else None
            except UserAlreadyParticipantError:
                info = await self.client(
                    functions.messages.CheckChatInviteRequest(invite_hash)
                )
                entity = getattr(info, "chat", None)
            except RPCError as exc:
                return f"Не удалось вступить: {type(exc).__name__}"

        if entity is None:
            return "Инвайт принят, но чат получить не удалось. Попробуй ещё раз."

        try:
            latest = await self.client.get_messages(entity, limit=1)
        except RPCError as exc:
            return f"Вступил, но читать не выходит: {type(exc).__name__}"
        return await self._register(entity, "live", latest)

    def _offline(self) -> str | None:
        """Why a command that needs the network cannot run right now.

        The client is built lazily and run() is a supervised task, so between
        startup and a restart backoff there is a real window where an admin's
        /add arrives with nothing connected. Telethon raises ConnectionError
        there, which is not an RPCError, so without this the handler dies and
        the admin gets no answer at all.
        """
        if self._client is None or not self._client.is_connected():
            if not registry.is_on(NAME):
                # Not "try in a minute": the reader stays down until /on, and
                # /add asking again for minutes would only say so later.
                return "Аккаунт-читатель не подключён: Telegram выключен, и проверить чат нечем."
            return registry.Later(
                "Аккаунт-читатель сейчас не подключён - идёт запуск или "
                "переподключение. Попробуй через минуту."
            )
        return None

    async def add(self, ref: str) -> str:
        if offline := self._offline():
            return offline
        kind, value = _parse_ref(ref)
        if kind == "invite":
            return await self._add_by_invite(value)

        try:
            entity = await self.client.get_entity(value)
        except (ValueError, RPCError) as exc:
            return f"Не удалось найти «{value}»: {type(exc).__name__}"
        title = utils.get_display_name(entity) or value

        # Readable without joining? Then never join — that is the whole point.
        try:
            latest = await self.client.get_messages(entity, limit=1)
            mode = "poll"
        except RPCError:
            if tg_store.joins_today() >= MAX_JOINS_PER_DAY:
                return _join_limit_msg(title)
            # Before it is sent: a join that fails halfway, or a chat that is
            # removed again, was asked for all the same.
            tg_store.joined(title)
            try:
                await self.client(functions.channels.JoinChannelRequest(entity))
                latest = await self.client.get_messages(entity, limit=1)
                mode = "live"
            except RPCError as exc:
                return f"Нет доступа к «{title}»: {type(exc).__name__}"

        return await self._register(entity, mode, latest)

    async def drop(self, ref: str) -> str:
        # Local first: a chat that was deleted, or that kicked the account, can no
        # longer be resolved — and that is exactly when removing it matters most.
        if source := _find_local(ref):
            tg_store.remove_source(source["tg_id"])
            log.info("chat removed: %s (%s)", source["title"], source["tg_id"])
            # The account stays in the chat: leaving en masse is its own ban signal.
            return f"Удалён «{source['title']}»."

        kind, value = _parse_ref(ref)
        if kind == "invite":
            return "Инвайт-ссылку не сопоставить с источником. Возьми id из /list."
        if offline := self._offline():
            return offline
        try:
            tg_id = utils.get_peer_id(await self.client.get_entity(value))
        except (ValueError, RPCError):
            return f"Не удалось найти «{value}»."
        if not tg_store.remove_source(tg_id):
            return "Такого источника нет."
        log.info("chat removed: %s", tg_id)
        return "Удалён из списка."


def build() -> TelegramSource:
    tg_store.install(MAX_JOINS_PER_DAY)
    return TelegramSource()
