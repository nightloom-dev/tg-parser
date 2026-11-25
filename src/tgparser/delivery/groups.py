"""A group's side of the bot: the chat a Team plan's feed goes to.

A group is bought in the owner's DM (/tariff → «Team для группы», billing.py)
and bound to its chat by the link the payment gives,
`t.me/<bot>?startgroup=<token>`: Telegram adds the bot to the group the
owner picks and sends `/start <token>` there, which binds the chat and uses
the token up (store.group_bind). Added without one, the bot says in the group
how a feed is connected, and nothing else.

From then on Telegram says what becomes of the bot there (my_chat_member):
removed, or no longer allowed to write — the feed stops, the owner is told
in their DM and it is counted — and back. A group made a supergroup gets a
new chat id, which moves everywhere the old one was kept (store.group_migrate).
/settings in a group says who sets its feed up, and links to it in the DM;
the screens themselves are account.py's. In a group with topics, /here sent
in one by its owner or an admin sends the feed there.
"""

import asyncio
import logging
from collections.abc import Callable

from aiogram import F, Router
from aiogram.enums import ChatMemberStatus, ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject
from aiogram.types import ChatMemberUpdated, InlineKeyboardButton, InlineKeyboardMarkup, Message

from ..core import store, users
from . import account, billing, texts

log = logging.getLogger(__name__)

router = Router(name="groups")
_GROUP = F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP})
router.message.filter(_GROUP)
router.my_chat_member.filter(_GROUP)

# Wakes the outbox's sender (telegram._poke), set by telegram.py.
poke: Callable[[], None] = lambda: None

# Seconds after being added without a link before saying how a feed is
# connected: the `/start <token>` of a link comes right after the bot is
# added, and a group bound by it is told that instead.
GREET_AFTER = 5.0
# The greetings waiting out GREET_AFTER: held, so none is collected mid-wait.
_greetings: set[asyncio.Task] = set()

# Who the bot is to a group it is in, by what Telegram says it is there.
_IN = (ChatMemberStatus.CREATOR, ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.MEMBER)


def _forum(chat) -> None:
    """Whether the chat has topics, as this update shows it."""
    store.group_forum(chat.id, bool(getattr(chat, "is_forum", False)))


def _bound(group: users.User) -> dict:
    # To the owner, in the owner's language — a group's own (users.User.lang)
    # — whoever added the bot there.
    with texts.use(group.lang):
        return billing.message(texts.group_bound_notice(group), "menu", group)


def _kept(group: users.User) -> dict:
    """The owner's notice of a chat's ended group renewed by their link: its
    feed is the one it had — set up by whoever owned it before — not their
    first profile, which store.group_bind copies only into a chat with none."""
    with texts.use(group.lang):
        return billing.message(texts.group_kept_notice(group), "menu", group)


def _moved(group: users.User) -> dict:
    """The owner's notice of what became of the bot in their group."""
    with texts.use(group.lang):
        if not group.present:
            text = texts.group_removed_notice(group)
        elif not group.can_post:
            text = texts.group_muted_notice(group)
        else:
            text = texts.group_back_notice(group)
        return billing.message(text, "menu", group)


def flags(chat_id: int, present: bool, can_post: bool) -> users.User | None:
    """The bot's place in a group as Telegram says it now (store.group_flags):
    when it may no longer write there, what was queued for the group is
    dropped — counted skipped, as for a person who blocked the bot. The
    owner is told either way, and the sender woken for that."""
    group = store.group_flags(chat_id, present, can_post, _moved)
    if group is None:
        return None
    if not group.reachable and (dropped := store.outbox_skip(chat_id)):
        log.info("group %s: %d message(s) queued for it dropped", group.group, dropped)
    log.info("group %s (%s): in it %s, may write %s", group.group, chat_id, present, can_post)
    poke()
    return group


def moved(old: int, new: int) -> None:
    """Telegram made a group a supergroup, under a new chat id."""
    if store.group_migrate(old, new):
        log.info("group chat %s is %s now", old, new)
        poke()


@router.message(Command("start"))
async def cmd_start(m: Message, command: CommandObject) -> None:
    """`/start <token>` from a payment's link: the group bound to this chat
    — or, to a chat whose group's Team ended, that group renewed by it
    (store.group_bind). Without one, or with one used up, the group is told
    how, or that its feed is connected already, or ended."""
    _forum(m.chat)
    token = (command.args or "").strip()
    known = store.group_at(m.chat.id)
    if known is not None and (known.allows.group or not token):
        await m.answer(texts.GROUP_ALREADY if known.allows.group else texts.GROUP_ENDED)
        if token:
            _held(token, m.chat.title)
        _wrote(known)
        return
    if not token:
        await m.answer(texts.GROUP_HOW)
        return
    group = store.group_bind(token, m.chat.id, m.chat.title,
                             _kept if known is not None and known.profiles else _bound)
    if group is None:
        await m.answer(texts.GROUP_ENDED if known is not None else texts.GROUP_TOKEN_USED)
        return
    log.info("group %s bound to chat %s by %s", group.group, m.chat.id,
             m.from_user.id if m.from_user else "?")
    poke()
    await m.answer(texts.GROUP_BOUND)


def _held(token: str, title: str | None) -> None:
    """A paid group's link used in a chat whose feed runs already: nothing
    is bound there (store.group_bind), and the group is told only that its
    feed is connected. The link's payer — maybe a member there, not its
    owner, who cannot renew it — is told in their DM that the link still
    works in another group, until when the term they paid for runs, which
    started at the payment, and the invoice to name to support if a second
    feed was not what they wanted."""
    group = store.group_of_link(token)
    if group is None:
        return
    with texts.use(group.lang):
        body = billing.message(texts.team_link_held(group, title, store.group_paid(group.group)),
                               "menu", group)
    store.outbox_add([group.owner], batch=f"group:{group.owner}", body=body)
    log.info("group %s: its link was used in a chat whose feed runs, its owner told",
             group.group)
    poke()


@router.message(Command("settings"))
async def cmd_settings(m: Message) -> None:
    """Who sets this group's feed up — its owner and its admins — and the
    button to its settings in the DM."""
    _forum(m.chat)
    group = store.group_at(m.chat.id)
    if group is None:
        await m.answer(texts.GROUP_HOW)
        return
    markup = None
    if account.bot_name:
        markup = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
            text=texts.GROUP_SETTINGS,
            url=f"https://t.me/{account.bot_name}?start=g{group.group}")]])
    await m.answer(texts.group_who(group, store.user(group.owner)), reply_markup=markup)
    _wrote(group)


@router.message(Command("here"))
async def cmd_here(m: Message) -> None:
    """The topic this is sent in becomes the one the group's feed goes to —
    sent in General, back to General. Its owner's or an admin's to say."""
    _forum(m.chat)
    group = store.group_at(m.chat.id)
    if group is None:
        await m.answer(texts.GROUP_HOW)
        return
    if not getattr(m.chat, "is_forum", False):
        await m.answer(texts.HERE_NO_TOPICS)
        return
    allowed = await account.may_edit(m.bot, group, m.from_user.id) if m.from_user else False
    if not allowed:
        await m.answer(texts.GROUP_CHECK_FAILED if allowed is None else texts.HERE_NOT_YOURS)
        return
    thread = m.message_thread_id if m.is_topic_message else None
    # A message in a topic answers its first one, the topic's creation, unless
    # it answers another: then the name is not known.
    created = getattr(m.reply_to_message, "forum_topic_created", None)
    store.group_thread(m.chat.id, thread, created.name if created else None)
    log.info("group %s: its feed goes to topic %s, by %s", group.group, thread, m.from_user.id)
    await m.answer(texts.here_set(bool(thread)))
    _wrote(group)


def _wrote(group: users.User) -> None:
    """The bot just wrote in a group marked as one it may not write in: it
    may again. Telegram says nothing when a group's own rights for everyone
    come back — only the bot's own place there is told (on_member) — so the
    owner is asked to write /settings there, and this is what reads it."""
    if group.present and not group.can_post:
        flags(group.id, True, True)


@router.my_chat_member()
async def on_member(event: ChatMemberUpdated) -> None:
    """What became of the bot in a group: added, removed, or allowed to
    write or not. A chat with no feed added it without a link, and is told,
    once the link's own `/start` has had its moment, how one is connected."""
    new, chat = event.new_chat_member, event.chat.id
    present = new.status in _IN or (new.status == ChatMemberStatus.RESTRICTED
                                     and bool(getattr(new, "is_member", False)))
    can_post = present and (new.status != ChatMemberStatus.RESTRICTED
                            or bool(getattr(new, "can_send_messages", False)))
    if store.group_at(chat) is not None:
        flags(chat, present, can_post)
        _forum(event.chat)
        return
    was = event.old_chat_member.status
    if present and can_post and was in (ChatMemberStatus.LEFT, ChatMemberStatus.KICKED):
        task = asyncio.create_task(_greet(event))
        _greetings.add(task)
        task.add_done_callback(_greetings.discard)


async def _greet(event: ChatMemberUpdated) -> None:
    await asyncio.sleep(GREET_AFTER)
    if store.group_at(event.chat.id) is not None:
        return
    try:
        await event.bot.send_message(event.chat.id, texts.GROUP_HOW)
    except TelegramAPIError as exc:
        log.info("chat %s: not told how a feed is connected: %s", event.chat.id, exc)


@router.message(F.migrate_to_chat_id)
async def on_migrate_to(m: Message) -> None:
    moved(m.chat.id, m.migrate_to_chat_id)


@router.message(F.migrate_from_chat_id)
async def on_migrate_from(m: Message) -> None:
    moved(m.migrate_from_chat_id, m.chat.id)


@router.message(F.forum_topic_created)
async def on_topic(m: Message) -> None:
    """A topic made: the chat has topics."""
    store.group_forum(m.chat.id, True)


@router.message(F.new_chat_title)
async def on_title(m: Message) -> None:
    store.group_title(m.chat.id, m.new_chat_title)
