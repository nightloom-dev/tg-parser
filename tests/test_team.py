"""Team: a feed into a Telegram group, bought by its owner in the DM, bound
to the group by a one-time link, with «Беру» on its cards.

Run through test_pipeline.py at the repo root.
"""

import asyncio
import contextlib
import json
from collections import defaultdict
from datetime import UTC, datetime
from itertools import pairwise

from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramMigrateToChat,
    TelegramNetworkError,
)
from aiogram.methods import SendMessage
from aiogram.types import (
    CallbackQuery,
    Chat,
    ChatMemberBanned,
    ChatMemberLeft,
    ChatMemberMember,
    ChatMemberOwner,
    ChatMemberRestricted,
    ChatMemberUpdated,
    ForumTopicCreated,
    Message,
    Update,
    User,
)

from src.tgparser.core import notify, store, users
from src.tgparser.core.config import cfg
from src.tgparser.delivery import account, billing, groups, outbox, texts
from src.tgparser.delivery import telegram as bot
from tests.helpers import (
    MATCHED,
    ORDER,
    FakeClock,
    Msg,
    Phone,
    args,
    everything,
    flush,
    gibberish,
    nobody,
    patched,
    set_up,
)

DAY = users.DAY
METHOD = SendMessage(chat_id=1, text="x")
BOT_NAME = "feed_test_bot"
ME = User(id=4242, is_bot=True, first_name="Лента")
TITLE = "Студия"


# --- helpers -------------------------------------------------------------------

def _forget(owners: tuple[int, ...], chats: tuple[int, ...]) -> None:
    """The owners' groups gone, and everything kept under their chats."""
    db = store.conn()
    marks = ",".join("?" * len(owners))
    chats = (*chats, *(r[0] for r in db.execute(
        f"SELECT chat_id FROM groups WHERE owner IN ({marks}) AND chat_id IS NOT NULL", owners)))
    db.execute(f"DELETE FROM groups WHERE owner IN ({marks})", owners)
    for chat in chats:
        for table, column in (("takes", "chat_id"), ("profiles", "user_id"), ("outbox", "chat_id"),
                              ("deliveries", "chat_id"), ("user_days", "user_id")):
            db.execute(f"DELETE FROM {table} WHERE {column} = ?", (chat,))
    for owner in owners:
        for table, column in (("deliveries", "chat_id"), ("user_days", "user_id")):
            db.execute(f"DELETE FROM {table} WHERE {column} = ?", (owner,))
    db.commit()


@contextlib.contextmanager
def _team(*owners: int, chats: tuple[int, ...] = ()):
    """Owners and groups that are nobody's to begin with, and again after;
    every link made with the bot's name."""
    _forget(owners, chats)
    with nobody(*owners), patched(account, "bot_name", BOT_NAME):
        try:
            yield
        finally:
            _forget(owners, chats)


def _in_group(user_id: int, name: str, chat: int) -> Phone:
    """A person in the group `chat`: what they type and tap is in its chat."""
    phone = Phone(user_id, name, chat_type="supergroup")
    phone.chat = Chat(id=chat, type="supergroup", title=TITLE)
    return phone


def _bound(owner: int, chat: int, days: int = 30) -> users.User:
    """A group paid for and bound to `chat`, without the screens: what the
    checks about the feed start from."""
    payment = store.payment_open(owner, "team", 1, users.PRICES[("team", 1)])
    paid = store.pay(payment, lambda g: {"text": "оплачено"}, "test")
    assert paid is not None and paid.group
    found = store.group_bind(store.group_token(paid.group), chat, TITLE,
                             lambda g: {"text": "подключена"})
    assert found is not None
    if days != 30:
        store.set_group_plan(found.group, "team", store.now() + days * DAY)
    return store.group(found.group)


def _restricted(can_send: bool) -> ChatMemberRestricted:
    rights = {n: can_send for n, f in ChatMemberRestricted.model_fields.items()
              if f.is_required() and n.startswith("can_")}
    return ChatMemberRestricted(user=ME, is_member=True, until_date=datetime.now(UTC), **rights)


def _bot_is(phone: Phone, new, old=None) -> None:
    """Telegram says what the bot is in the phone's group now."""
    phone._feed(Update(update_id=1, my_chat_member=ChatMemberUpdated(
        chat=phone.chat, from_user=phone.who, date=datetime.now(UTC),
        old_chat_member=old or ChatMemberMember(user=ME), new_chat_member=new)))


def _order(name: str) -> tuple[int, dict]:
    payload = dict(ORDER, **MATCHED, title=f"Заказ {name}", source="telegram:-1004040")
    return store.insert_order(f"team {name} {gibberish(len(name) * 5)}", payload, ["l"]), payload


def _deliver(name: str) -> int:
    order_id, payload = _order(name)
    asyncio.run(bot.deliver(order_id, payload, ["l"]))
    return order_id


def _owed(chat: int) -> list:
    return store.conn().execute("SELECT * FROM outbox WHERE chat_id = ? ORDER BY id",
                                (chat,)).fetchall()


def _said(chat: int) -> list[str]:
    """The texts of the messages (not cards) owed to a chat."""
    return [json.loads(r["body"])["text"] for r in _owed(chat) if r["body"]]


def _cards(took: list, chat: int) -> list[tuple[str, object]]:
    return [(text, markup) for to, text, markup in took if to == chat]


def _labels(markup) -> list[str]:
    return [b.text for row in markup.inline_keyboard for b in row]


def _message_id(order_id: int, chat: int) -> int:
    (row,) = [d for d in store.list_deliveries(order_id) if d["chat_id"] == chat]
    return row["message_id"]


# --- buying and binding ------------------------------------------------------------

def test_team_is_paid_once_by_an_admin_under_the_stub_and_bound_by_its_link():
    owner_id, chat, stray = 8701, -100_870_100, -100_870_200
    alerts: list[str] = []

    async def told(text: str) -> bool:
        alerts.append(text)
        return True

    with _team(owner_id, chats=(chat, stray)), patched(account, "ADMINS", {owner_id}), \
            patched(cfg, "stars_per_usd", 0), \
            patched(notify, "alert", told), patched(billing, "_owed", notify.Owed()):
        assert not billing.live()
        set_up(owner_id)
        pro_until = store.now() + 10 * DAY
        store.set_plan(owner_id, "pro", pro_until)
        owner = Phone(owner_id)
        owner.send("/tariff")
        assert texts.TEAM_BUTTON in owner.labels()
        owner.tap(texts.TEAM_BUTTON)
        assert owner.labels() == [texts.buy_button("team", m) for m in (0, 1, 3, 12)] + [
            texts.TO_PLANS]
        assert "$49" in owner.text() and "$129" in owner.text() and "$490" in owner.text()
        owner.tap(texts.buy_button("team", 1))
        assert "тестовый счёт" in owner.text() and owner.labels() == [
            texts.TEST_PAY, texts.TO_PLANS]
        (payment,) = store.conn().execute(
            "SELECT * FROM payments WHERE user_id = ? AND status = 'open'", (owner_id,)).fetchall()
        assert payment["group_id"] is None, "a new group's, made by the payment"

        assert owner.tap(texts.TEST_PAY) == ""
        (group,) = store.groups_of(owner_id)
        assert group.plan == "team" and abs(group.paid_until - store.now() - 30 * DAY) < 60
        assert not group.set_up and not group.gets_cards, "nothing goes before it is added"
        me = store.user(owner_id)
        assert (me.plan, me.paid_until) == ("pro", pro_until), \
            "the owner's own Pro is not recounted into Team"
        # The group's menu, with the one-time link that adds the bot.
        token = store.group_token(group.group)
        link = f"https://t.me/{BOT_NAME}?startgroup={token}"
        assert token and [b.url for b in owner.buttons() if b.text == texts.GROUP_ADD] == [link]
        assert owner.press(f"{billing.TEST_PAID}{payment['id']}") == texts.INVOICE_GONE
        assert len(store.groups_of(owner_id)) == 1 and len(alerts) == 1, "paid once, told once"

        (notice,) = [json.loads(r["body"]) for r in _owed(owner_id) if r["batch"].startswith("plan:")]
        assert notice["text"] == texts.team_paid_notice(group)
        assert link in json.dumps(notice["markup"]), "the link is in the DM too"
        # A tap that would change a group not added yet only says to add it.
        assert owner.press(f"u:g{group.group}:go:sec") == texts.GROUP_NOT_ADDED

        # Added without the link: told how, and nothing bound.
        stranger = _in_group(8702, "Борис", stray)
        assert stranger.send("/start") == [texts.GROUP_HOW]
        assert stranger.send(f"/start {'x' * 22}") == [texts.GROUP_TOKEN_USED]
        assert store.group_at(stray) is None
        added = ChatMemberUpdated(chat=stranger.chat, from_user=stranger.who,
                                  date=datetime.now(UTC), old_chat_member=ChatMemberLeft(user=ME),
                                  new_chat_member=ChatMemberMember(user=ME)).as_(stranger.bot)
        with patched(groups, "GREET_AFTER", 0):
            asyncio.run(groups._greet(added))
        assert stranger.sent[-1] == texts.GROUP_HOW, "added by hand, told how a feed is connected"

        # By the link: bound, its feed the owner's first profile.
        member = _in_group(8703, "Вера", chat)
        today = store.day()
        bound = store.group_counts(today, today)["bound"]
        assert member.send(f"/start {token}") == [texts.GROUP_BOUND]
        group = store.group(group.group)
        assert group.set_up and group.id == chat and group.name == TITLE and group.gets_cards
        assert group.settings == store.user(owner_id).settings
        assert store.group_token(group.group) is None, "the link is used up"
        assert texts.group_bound_notice(group) in _said(owner_id)
        assert stranger.send(f"/start {token}") == [texts.GROUP_TOKEN_USED], "one-time"
        assert member.send(f"/start {token}") == [texts.GROUP_ALREADY]
        added = added.model_copy(update={"chat": member.chat}).as_(member.bot)
        before = len(member.sent)
        with patched(groups, "GREET_AFTER", 0):
            asyncio.run(groups._greet(added))
        assert len(member.sent) == before, "a group bound by its link is not told how again"

        # /settings in the group: who sets it up, and the way to it.
        (who,) = member.send("/settings")
        assert who == texts.group_who(group, store.user(owner_id))
        assert [b.url for b in member.buttons()] == [
            f"https://t.me/{BOT_NAME}?start=g{group.group}"]
        counts = store.group_counts(today, today)
        assert (counts["total"], counts["active"], counts["bound"]) == (1, 1, bound + 1)

        # A second group is bought apart, and runs apart.
        owner.send("/tariff")
        owner.tap(texts.TEAM_BUTTON)
        owner.tap(texts.buy_button("team", 3))
        owner.tap(texts.TEST_PAY)
        first, second = store.groups_of(owner_id)
        assert first.paid_until == group.paid_until and not second.set_up
        assert abs(second.paid_until - store.now() - 91 * DAY) < 2 * DAY

        # Renewing a group extends that group alone.
        owner.send(f"/start g{first.group}")
        owner.tap(texts.GROUP_RENEW)
        owner.tap(texts.buy_button("team", 1))
        owner.tap(texts.TEST_PAY)
        assert store.group(first.group).paid_until == first.paid_until + 30 * DAY
        assert store.group(second.group).paid_until == second.paid_until
        assert store.user(owner_id).paid_until == pro_until


# --- the cards and «Беру» ------------------------------------------------------------

def test_a_group_card_has_take_and_a_group_profile_is_its_own():
    owner_id, chat = 8711, -100_871_100
    with _team(owner_id, chats=(chat,)):
        set_up(owner_id)
        group = _bound(owner_id, chat)
        order_id = _deliver("в группу")
        took = flush()
        ((card, markup),) = _cards(took, chat)
        assert _labels(markup) == [texts.TAKE_BUTTON]
        assert markup.inline_keyboard[-1][0].callback_data == f"take:{order_id}:1"
        assert texts.PITCH_BUTTON not in _labels(markup) and "🚫 Блок" not in _labels(markup)
        assert any(markup and texts.PITCH_BUTTON in _labels(markup)
                   for _, markup in _cards(took, owner_id)), "the owner's own card keeps «Отписал»"

        # The owner's tap on the group's screen changes the group's profile...
        owner = Phone(owner_id)
        owner.send(f"/start g{group.group}")
        assert texts.group_head(store.group(group.group)) in owner.text()
        owner.tap(texts.PARTS["sec"])
        assert all(b.callback_data.startswith(f"u:g{group.group}") for b in owner.buttons())
        owner.tap(texts.section_button("order", True))
        assert store.group(group.group).settings.sections == ["vacancy"]
        assert store.user(owner_id).settings.sections == ["order", "vacancy"], \
            "and not the owner's"
        # ...and theirs their own.
        owner.send("/settings")
        owner.tap(texts.PARTS["sec"])
        owner.tap(texts.section_button("vacancy", True))
        assert store.user(owner_id).settings.sections == ["order"]
        assert store.group(group.group).settings.sections == ["vacancy"]

        _deliver("только владельцу")
        order = "Заказ только владельцу"
        took = flush()
        assert any(order in text for text, _ in _cards(took, owner_id)) and \
            not _cards(took, chat), \
            "an order goes by each one's own profile"


def test_two_quick_takes_have_one_winner_and_a_release_frees_it():
    owner_id, chat = 8721, -100_872_100
    with _team(owner_id, 8722, chats=(chat,)):
        set_up(owner_id)
        _bound(owner_id, chat)
        order_id = _deliver("беру")
        flush()
        card = _message_id(order_id, chat)
        alice, bob = _in_group(8722, "Алиса", chat), _in_group(8723, "Боб", chat)
        take, release = f"take:{order_id}:1", f"take:{order_id}:0"

        def tap(phone: Phone, data: str) -> Update:
            return Update(update_id=1, callback_query=CallbackQuery(
                id="1", from_user=phone.who, chat_instance="ci", data=data,
                message=Message(message_id=card, date=datetime.now(UTC), chat=phone.chat)))

        async def both() -> None:
            await asyncio.gather(bot.dp.feed_update(alice.bot, tap(alice, take)),
                                 bot.dp.feed_update(bob.bot, tap(bob, take)))

        with patched(bot, "bot", alice.bot):
            asyncio.run(both())
        answers = {alice.toasts[-1], bob.toasts[-1]}
        holder = store.taken(chat, order_id)
        winner, loser = (alice, bob) if holder["user_id"] == alice.who.id else (bob, alice)
        assert winner.toasts[-1] == texts.TAKE_ON and not winner.alerts[-1]
        assert loser.toasts[-1] == texts.take_held(winner.who.full_name) and loser.alerts[-1], \
            answers
        today = store.day()
        assert store.user_numbers(chat, today, today).get("took") == 1, "one take, one count"

        # Everyone sees who took it, and the button lets it go.
        winner.press(take, card)
        assert winner.toasts[-1] == texts.TAKE_MINE
        assert texts.taken_line(winner.who.full_name) in winner.text(card)
        (button,) = winner.buttons(card)
        assert (button.text, button.callback_data) == (
            texts.taken_button(winner.who.full_name), release)

        assert loser.press(release, card) == texts.take_held(winner.who.full_name), \
            "only who took it can let it go"
        assert store.taken(chat, order_id)["user_id"] == winner.who.id
        assert winner.press(release, card) == texts.TAKE_OFF
        assert store.taken(chat, order_id) is None
        assert store.user_numbers(chat, today, today).get("took") is None, "a let-go uncounted"
        assert winner.press(release, card) == texts.TAKE_FREE
        assert loser.press(take, card) == texts.TAKE_ON
        assert store.taken(chat, order_id)["user_id"] == loser.who.id, "another takes it then"
        assert winner.press(take, card) == texts.take_held(loser.who.full_name)
        counts = store.group_counts(today, today)
        assert counts["took"] == 1 and counts["cards"] == 1

        # Not on a card this group was not sent, nor outside a group.
        other = _deliver("не сюда")
        store.outbox_skip(chat)
        assert alice.press(f"take:{other}:1", card) == texts.STALE
        assert alice.press("take:424242424:1", card) == texts.order_gone(bot.ORDER_DAYS,
                                                                         texts.TAKE_GONE)
        assert Phone(owner_id).press(take, 1) == texts.TAKE_DM
        assert alice.press(take, card + 1) == texts.STALE, "nor on a message not its card"
        assert alice.press(f"pitch:{order_id}:1", card) == texts.STALE, \
            "«Отписал» is a DM's: the group's card is everyone's"

        # A tap in the group proves nothing of the tapper's own DM.
        set_up(alice.who.id)
        store.set_flag(alice.who.id, "reachable", False)
        alice.press(take, card)
        assert not store.user(alice.who.id).reachable
        Phone(alice.who.id).send("/settings")
        assert store.user(alice.who.id).reachable, "a word in the DM does"


# --- what Telegram says of the bot in a group --------------------------------------

def test_a_group_the_bot_was_removed_from_gets_nothing_and_its_owner_is_told():
    owner_id, chat = 8731, -100_873_100
    with _team(owner_id, chats=(chat,)):
        set_up(owner_id)
        group = _bound(owner_id, chat)
        member = _in_group(8732, "Вера", chat)
        _deliver("до того как убрали")
        assert _owed(chat), "a card queued for the group"

        today = store.day()
        removed = store.group_counts(today, today)["removed"]
        _bot_is(member, ChatMemberBanned(user=ME, until_date=datetime.now(UTC)))
        group = store.group(group.group)
        assert not group.present and not group.gets_cards
        assert not _owed(chat), "what was queued for it is dropped"
        assert texts.group_removed_notice(group) in _said(owner_id), "the owner is told in the DM"
        assert store.group_counts(today, today)["removed"] == removed + 1, "counted"
        _deliver("после")
        assert not _owed(chat) and not _cards(flush(), chat), "and nothing more goes there"

        # Back by any link: told, and cards go again.
        _bot_is(member, ChatMemberMember(user=ME), ChatMemberLeft(user=ME))
        group = store.group(group.group)
        assert group.gets_cards and texts.group_back_notice(group) in _said(owner_id)
        flush()

        # No right to write: the same, as a mute.
        _bot_is(member, _restricted(False))
        group = store.group(group.group)
        assert group.present and not group.can_post and not group.gets_cards
        assert texts.group_muted_notice(group) in _said(owner_id)
        _bot_is(member, _restricted(True), _restricted(False))
        assert store.group(group.group).gets_cards

        # Found out only when a card is sent: the same again, and nothing lost.
        order_id = _deliver("отказ")

        async def kicked(chat_id, text, markup):
            if chat_id == chat:
                raise TelegramForbiddenError(
                    method=METHOD, message="Forbidden: bot was kicked from the supergroup chat")
            return 1

        flush(kicked)
        assert not store.group(group.group).present
        assert store.reach(order_id)["lost"] == 0, "a group gone is skipped, not lost"
        _bot_is(member, ChatMemberMember(user=ME), ChatMemberLeft(user=ME))
        order_id = _deliver("без прав")

        async def muted(chat_id, text, markup):
            if chat_id == chat:
                raise TelegramBadRequest(
                    method=METHOD, message="Bad Request: not enough rights to send text messages")
            return 1

        flush(muted)
        group = store.group(group.group)
        assert group.present and not group.can_post and store.reach(order_id)["lost"] == 0
        # Rights given back to everyone come with no word from Telegram: the
        # owner is asked to write /settings there, and its answer reads it.
        assert "/settings" in texts.group_muted_notice(group)
        member.send("/settings")
        group = store.group(group.group)
        assert group.gets_cards and texts.group_back_notice(group) in _said(owner_id)

        # A forum whose general topic is closed is a group the bot may not
        # write in, not a card to give up on.
        order_id = _deliver("закрытая тема")

        async def closed(chat_id, text, markup):
            if chat_id == chat:
                raise TelegramBadRequest(method=METHOD, message="Bad Request: TOPIC_CLOSED")
            return 1

        flush(closed)
        assert not store.group(group.group).can_post and store.reach(order_id)["lost"] == 0


def test_a_group_with_topics_sends_its_feed_to_the_topic_here_was_sent_in():
    owner_id, chat = 8790, -100_879_000
    with _team(owner_id, chats=(chat,)):
        set_up(owner_id)
        group = _bound(owner_id, chat)
        owner, member = Phone(owner_id), _in_group(owner_id, "Анна", chat)

        # No topics: no button for one, and /here says there is none.
        owner.press(f"u:g{group.group}:go:menu")
        assert not any("🧵" in label for label in owner.labels())
        assert member.send("/here") == [texts.HERE_NO_TOPICS]

        # A topic made: the chat has topics, and /here in one sends the feed there.
        member.chat = Chat(id=chat, type="supergroup", title=TITLE, is_forum=True)
        start = Message(message_id=40, date=datetime.now(UTC), chat=member.chat,
                        forum_topic_created=ForumTopicCreated(name="Заказы", icon_color=0))
        member._feed(Update(update_id=1, message=start))
        assert store.group(group.group).forum
        before = len(member.sent)
        member._feed(Update(update_id=1, message=Message(
            message_id=41, date=datetime.now(UTC), chat=member.chat, from_user=member.who,
            text="/here", message_thread_id=40, is_topic_message=True, reply_to_message=start)))
        assert member.sent[before:] == [texts.here_set(True)]
        group = store.group(group.group)
        assert (group.thread, group.thread_name) == (40, "Заказы")
        owner.press(f"u:g{group.group}:go:menu")
        assert "🧵 Ветка: «Заказы»" in owner.labels()
        owner.press(f"u:g{group.group}:go:topic")
        assert "«Заказы»" in owner.text() and "/here" in owner.text()

        # A card goes into it; once the topic is deleted, into General.
        sent: list[tuple[int, int]] = []
        gone: list[int] = []

        async def post(chat_id, text, markup, thread=0):
            if thread in gone:
                raise TelegramBadRequest(method=METHOD, message="Bad Request: message thread not found")
            if chat_id == chat:
                sent.append((chat_id, thread))
            return 100 + len(sent)

        _deliver("в ветку")
        flush(post)
        gone.append(40)
        _deliver("в удалённую ветку")
        flush(post)
        assert sent == [(chat, 40), (chat, 0)], sent
        assert store.group(group.group).thread == 0

        # Someone who is neither the owner nor an admin may not move it.
        stranger = _in_group(8791, "Борис", chat)
        stranger.chat = member.chat
        assert stranger.send("/here") == [texts.HERE_NOT_YOURS]


def test_a_group_made_a_supergroup_moves_everything_to_its_new_id():
    owner_id, old, new = 8741, -870_574_100, -100_874_100
    with _team(owner_id, chats=(old, new)):
        set_up(owner_id)
        group = _bound(owner_id, old)
        order_id = _deliver("до переезда")
        flush()
        member = _in_group(8742, "Вера", old)
        member.press(f"take:{order_id}:1", _message_id(order_id, old))
        queued = _deliver("в очереди")
        settings = store.group(group.group).settings

        member._feed(Update(update_id=1, message=Message(
            message_id=2, date=datetime.now(UTC), chat=member.chat, migrate_to_chat_id=new)))
        moved = store.group(group.group)
        assert moved.id == new and store.group_at(old) is None and moved.settings == settings
        assert store.taken(new, order_id)["user_id"] == 8742 and store.taken(old, order_id) is None
        assert store.delivered(order_id, new) and not store.delivered(order_id, old)
        assert [r["order_id"] for r in _owed(new)] == [queued] and not _owed(old)
        today = store.day()
        assert store.user_numbers(new, today, today).get("took") == 1
        assert store.user_numbers(new, today, today).get("cards") == 1
        # The new chat says the same move again: nothing moves twice.
        member.chat = Chat(id=new, type="supergroup", title=TITLE)
        member._feed(Update(update_id=1, message=Message(
            message_id=3, date=datetime.now(UTC), chat=member.chat, migrate_from_chat_id=old)))
        assert store.group(group.group).id == new
        assert len(flush()) >= 1 and store.delivered(queued, new)

        # Found out when a card is sent: moved, and the card sent there.
        later, newer = -870_574_100, -100_874_999
        store.group_migrate(new, later)

        async def migrated(chat_id, text, markup):
            if chat_id == later:
                raise TelegramMigrateToChat(method=METHOD, message="migrated",
                                            migrate_to_chat_id=newer)
            return 7

        third = _deliver("при отправке")
        try:
            flush(migrated)
            assert store.group(group.group).id == newer and store.delivered(third, newer)
            assert store.reach(third)["lost"] == 0
            assert store.reach(third)["sent"] >= 1, "a group's card counts as sent in /last"

            # Moved, and refused at the new id: the group's refusal still, so
            # the group is marked and the owner told — not a card lost.
            store.group_migrate(newer, later)

            told: list[str] = []

            async def moved_and_gone(chat_id, text, markup):
                if chat_id == owner_id:
                    told.append(text)
                if chat_id == later:
                    raise TelegramMigrateToChat(method=METHOD, message="migrated",
                                                migrate_to_chat_id=newer)
                if chat_id == newer:
                    raise TelegramForbiddenError(method=METHOD,
                                                 message="Forbidden: bot was kicked")
                return 7

            fourth = _deliver("переехала и убрали")
            flush(moved_and_gone)
            group = store.group(group.group)
            assert group.id == newer and not group.present
            assert store.reach(fourth)["lost"] == 0
            assert texts.group_removed_notice(group) in told, "the owner told in the DM"
        finally:
            _forget((), (newer,))


def test_a_card_read_before_its_group_moved_goes_where_the_group_is():
    owner_id, old, new = 8791, -870_579_100, -100_879_100
    with _team(owner_id, chats=(old, new)):
        set_up(owner_id)
        _bound(owner_id, old)
        order_id = _deliver("прочитан до переезда")
        (row,) = _owed(old)
        groups.moved(old, new)
        sent: list[int] = []

        async def post(chat_id, text, markup):
            sent.append(chat_id)
            return 9

        with patched(bot, "_post", post):
            asyncio.run(bot._send_row(row))
        assert sent == [new] and store.delivered(order_id, new) and not _owed(new)


# --- the plan --------------------------------------------------------------------------

def test_a_group_s_plan_is_set_by_its_chat_id_and_one_with_no_end_sells_nothing():
    owner_id, chat = 8781, -100_878_100
    admin = Phone(7)
    with _team(owner_id, chats=(chat,)):
        set_up(owner_id)
        group = _bound(owner_id, chat)
        assert admin.send("/plan -100878999 team") == [texts.group_not_found("-100878999")]
        assert admin.send(f"/plan {chat} pro 30") == [texts.plan_wrong_kind(group)]
        # Team for a person is a new group of theirs, sent its link to add the bot.
        before = len(store.groups_of(owner_id))
        (said,) = admin.send(f"/plan {owner_id} team")
        given = store.groups_of(owner_id)
        assert len(given) == before + 1, given
        new = next(g for g in given if g.group != group.group)
        assert new.plan == "team" and new.paid_until is None and not new.set_up, new
        assert said == texts.group_given(new, store.user(owner_id)) and "без срока" in said
        (row,) = [r for r in _owed(owner_id) if "Тебе выдан Team" in r["body"]]
        assert f"startgroup={store.group_token(new.group)}" in row["body"] or \
            texts.GROUP_ADD in row["body"], row["body"]
        admin.send(f"/plan {chat} team")
        group = store.group(group.group)
        assert group.plan == "team" and group.paid_until is None and group.gets_cards

        # A plan with no end has nothing to renew: no price, and an old one refused.
        owner = Phone(owner_id)
        owner.press(f"u:g{group.group}:go:plan")
        assert "продлевать нечего" in owner.text() and owner.labels() == [texts.TO_MENU]
        assert owner.press(f"pay:grp:{group.group}:team:1") == texts.NO_OFFER

        # /users counts the groups, and /user lists the owner's.
        m = Msg(user_id=7)
        asyncio.run(bot.cmd_users(m, args("")))
        assert any("<b>Группы</b>" in reply for reply in m.replies)
        m = Msg(user_id=7)
        asyncio.run(bot.cmd_user(m, args(str(owner_id))))
        (text,) = m.replies
        assert "<b>Группы (Team)</b>" in text and f"<code>{chat}</code>" in text


def test_an_ended_group_is_renewed_by_a_new_link_in_its_own_chat():
    owner_id, chat = 8796, -100_879_600
    with _team(owner_id, chats=(chat,)), patched(billing, "poke", lambda: None):
        set_up(owner_id)
        group = _bound(owner_id, chat)
        store.set_group_plan(group.group, "team", store.now() - 5)
        asyncio.run(billing.check())
        member = _in_group(8797, "Вера", chat)
        assert member.send("/start") == [texts.GROUP_ENDED]

        # A new group bought and its link used in the old chat: the old group
        # renewed, with its profile and numbers, rather than a second one.
        payment = store.payment_open(owner_id, "team", 1, users.PRICES[("team", 1)])
        fresh = store.pay(payment, lambda g: {"text": "оплачено"}, "test")
        assert member.send(f"/start {store.group_token(fresh.group)}") == [texts.GROUP_BOUND]
        (only,) = store.groups_of(owner_id)
        assert only.group == group.group and only.id == chat and only.gets_cards
        assert abs(only.paid_until - store.now() - 30 * DAY) < 60
        assert store.conn().execute("SELECT group_id FROM payments WHERE id = ?",
                                    (payment,)).fetchone()[0] == group.group
        assert member.send("/start") == [texts.GROUP_ALREADY]


def test_a_link_used_where_a_feed_runs_binds_nothing_and_tells_its_payer():
    """A member who is not the owner cannot renew the group they are in,
    so «Team для группы» is the way they have; its link used in a chat whose
    feed runs binds nothing there, and the group alone was told so — its
    payer's term ran down unused (R14-005). The payer is told in the DM that
    nothing changed there, that the link still works in another group, until
    when the new group's term runs, and to write to support with the
    invoice's number if a second feed was not what they wanted."""
    owner_id, payer_id, chat = 8801, 8802, -100_880_100
    with _team(owner_id, payer_id, chats=(chat,)), patched(groups, "poke", lambda: None):
        set_up(owner_id)
        set_up(payer_id)
        group = _bound(owner_id, chat)
        payment = store.payment_open(payer_id, "team", 1, users.PRICES[("team", 1)])
        fresh = store.pay(payment, lambda g: {"text": "оплачено"}, "test")
        token = store.group_token(fresh.group)
        before = len(_owed(payer_id))
        member = _in_group(payer_id, "Вера", chat)
        assert member.send(f"/start {token}") == [texts.GROUP_ALREADY]
        assert store.group(group.group).owner == owner_id, "the running feed is untouched"
        assert store.group_token(fresh.group) == token, "and the link is not used up"
        (notice,) = [json.loads(r["body"]) for r in _owed(payer_id)][before:]
        assert notice["text"] == texts.team_link_held(store.group(fresh.group), TITLE, payment)
        for said in (f"«{TITLE}»", f"#{payment}", texts._day(fresh.paid_until), "/support"):
            assert said in notice["text"], (said, notice["text"])
        assert f"startgroup={token}" in json.dumps(notice["markup"]), \
            "with the button of the link that still works"
        assert member.send("/start") == [texts.GROUP_ALREADY]
        assert len(_owed(payer_id)) == before + 1, "a plain /start there tells nobody"


def test_a_group_taken_over_by_a_new_link_is_told_its_feed_was_kept():
    """B's link used in a chat whose group's Team ended — A's — moves that
    group to B with its profiles (store.group_bind), and B was told the feed
    was set up as their own first profile while it kept A's (R14-006). B is
    told the feed was kept as it was set up, with the button to change it."""
    a, b, chat = 8811, 8812, -100_881_100
    with _team(a, b, chats=(chat,)), patched(billing, "poke", lambda: None):
        set_up(a, users.Settings(sections=["order"], niches={"design": users.ALL}))
        set_up(b, users.Settings(sections=["vacancy"], niches={"video": users.ALL}))
        group = _bound(a, chat)
        store.set_group_plan(group.group, "team", store.now() - 5)
        asyncio.run(billing.check())
        payment = store.payment_open(b, "team", 1, users.PRICES[("team", 1)])
        fresh = store.pay(payment, lambda g: {"text": "оплачено"}, "test")
        before = len(_owed(b))
        member = _in_group(8813, "Вера", chat)
        assert member.send(f"/start {store.group_token(fresh.group)}") == [texts.GROUP_BOUND]
        (now,) = store.groups_of(b)
        assert now.group == group.group and now.settings.sections == ["order"] and \
            list(now.settings.niches) == ["design"], "the group's feed is the one it had"
        (notice,) = [json.loads(r["body"]) for r in _owed(b)][before:]
        assert notice["text"] == texts.group_kept_notice(now), notice["text"]
        assert "первый профиль" not in notice["text"]
        assert texts.GROUP_OPEN in json.dumps(notice["markup"], ensure_ascii=False)


def test_a_team_payment_settled_before_the_bot_knows_its_name_keeps_its_add_button():
    """The notice is drawn when the payment settles, and the link needs the
    bot's name, which Telegram is asked for at startup: a payment settled in
    the first pass after a restart, before it answered, said «добавь меня
    кнопкой «➕ Добавить в группу»» with no such button, for good (R14-007).
    The button is there all the same, and leads to the group's menu, which
    draws the link when it is tapped."""
    owner_id = 8821
    with _team(owner_id):
        set_up(owner_id)
        with patched(account, "bot_name", ""):
            payment = store.payment_open(owner_id, "team", 1, users.PRICES[("team", 1)])
            group = store.pay(payment, billing._paid, "test")
        (notice,) = [json.loads(r["body"]) for r in _owed(owner_id)
                     if r["batch"].startswith("plan:")]
        assert texts.GROUP_ADD in notice["text"]
        (add,) = [b for row in notice["markup"]["inline_keyboard"] for b in row
                  if b["text"] == texts.GROUP_ADD]
        owner = Phone(owner_id)
        owner.press(add["callback_data"])
        link = f"https://t.me/{BOT_NAME}?startgroup={store.group_token(group.group)}"
        assert [b.url for b in owner.buttons() if b.text == texts.GROUP_ADD] == [link], \
            "tapped once the name is known, the link is there"


def test_team_s_end_stops_the_group_and_tells_both():
    owner_id, chat, late_chat = 8751, -100_875_100, -100_875_200
    with _team(owner_id, chats=(chat, late_chat)), patched(billing, "poke", lambda: None):
        set_up(owner_id)
        group = _bound(owner_id, chat)
        flush()
        store.set_group_plan(group.group, "team", store.now() + DAY // 2)
        asyncio.run(billing.check())
        asyncio.run(billing.check())
        assert _said(owner_id).count(texts.group_ending_notice(store.group(group.group))) == 1, \
            "reminded once"
        flush()

        store.set_group_plan(group.group, "team", store.now() - 5)
        asyncio.run(billing.check())
        group = store.group(group.group)
        assert group.plan == users.DEFAULT_PLAN and not group.gets_cards
        assert group not in store.active_groups()
        assert texts.group_ended_notice(group) in _said(owner_id)
        assert _said(chat) == [texts.GROUP_ENDED], "the group is told too"
        assert store.user(owner_id).plan == "pro", "the owner's own plan is apart"
        _deliver("после конца")
        took = flush()
        assert [text for text, _ in _cards(took, chat)] == [texts.GROUP_ENDED], \
            "the group gets that it ended, and no card"

        # Ended before the bot was added: its link no longer binds, and is
        # offered nowhere; a renewal makes it good again.
        payment = store.payment_open(owner_id, "team", 1, users.PRICES[("team", 1)])
        waiting = store.pay(payment, lambda g: {"text": "оплачено"}, "test")
        token = store.group_token(waiting.group)
        store.set_group_plan(waiting.group, "team", store.now() - 5)
        asyncio.run(billing.check())
        assert store.group_token(waiting.group) is None
        stranger = _in_group(8752, "Вера", late_chat)
        assert stranger.send(f"/start {token}") == [texts.GROUP_TOKEN_USED]
        assert store.group_at(late_chat) is None, "nothing bound to a feed that ended"
        owner = Phone(owner_id)
        owner.send(f"/start g{waiting.group}")
        assert texts.GROUP_ADD not in owner.labels() and "Team закончился" in owner.text()
        payment = store.payment_open(owner_id, "team", 1, users.PRICES[("team", 1)],
                                     waiting.group)
        store.pay(payment, lambda g: {"text": "оплачено"}, "test")
        assert store.group_token(waiting.group) == token


def test_a_group_s_chat_is_sent_no_faster_than_telegram_allows_in_a_group():
    owner_id, chat = 8761, -100_876_100
    with _team(owner_id, chats=(chat,)):
        set_up(owner_id)
        _bound(owner_id, chat)
        for n in range(5):
            _deliver(f"темп {n}")
        clock = FakeClock()
        sent: dict[int, list[float]] = defaultdict(list)

        async def telegram(chat_id, text, markup):
            if "Заказ темп" in text:
                sent[chat_id].append(clock.now())
            return len(sent[chat_id])

        flush(telegram, clock=clock)
        assert len(sent[chat]) == len(sent[owner_id]) == 5
        assert all(b - a >= outbox.PER_GROUP for a, b in pairwise(sent[chat])), sent[chat]
        assert any(b - a < outbox.PER_GROUP for a, b in pairwise(sent[owner_id])), \
            "a person's chat keeps its own, quicker pace"


# --- who may change a group ---------------------------------------------------------------

def test_another_s_group_is_not_theirs_to_change():
    owner_id, other_id, chat = 8771, 8772, -100_877_100
    with _team(owner_id, other_id, chats=(chat,)):
        set_up(owner_id)
        set_up(other_id)
        group = _bound(owner_id, chat)
        other = Phone(other_id)
        other.send("/settings")
        assert other.press(f"u:g{group.group}:go:menu") == texts.GROUP_GONE and other.alerts[-1]
        assert texts.MENU_HEAD in other.text(), "and their own menu instead"
        assert other.press(f"u:g{group.group}.0:tog:sec:order") == texts.GROUP_GONE
        assert store.group(group.group).settings.sections == ["order", "vacancy"], \
            "nothing changed"
        assert other.send(f"/start g{group.group}")[0] == texts.GROUP_GONE
        assert other.press(f"pay:grp:{group.group}:team:1") == texts.GROUP_PAY_OWNER

        # The group's admin may, asked of Telegram at the tap.
        fake = type(other.bot)
        plain = fake.__call__

        async def admin(self, method, request_timeout=None):
            if type(method).__name__ == "GetChatMember":
                return ChatMemberOwner(user=other.who, is_anonymous=False)
            return await plain(self, method, request_timeout)

        with patched(fake, "__call__", admin):
            other.send(f"/start g{group.group}")
            assert texts.group_head(store.group(group.group)) in other.text()
        assert other.press(f"u:g{group.group}:go:menu") == texts.GROUP_GONE, \
            "and no longer once they are not"

        # Telegram that cannot be asked is no answer that they may not.
        async def down(self, method, request_timeout=None):
            if type(method).__name__ == "GetChatMember":
                raise TelegramNetworkError(method=method, message="timeout")
            return await plain(self, method, request_timeout)

        with patched(fake, "__call__", down):
            assert other.press(f"u:g{group.group}:go:menu") == texts.GROUP_CHECK_FAILED
            assert other.send(f"/start g{group.group}")[0] == texts.GROUP_CHECK_FAILED


def test_team_for_a_new_group_is_paid_in_stars():
    """Team in Stars, as in crypto: the payment makes the group, and its
    owner gets the link that adds the bot to it."""
    owner = 8109

    async def told(text: str) -> bool:
        return True

    with _team(owner), patched(notify, "alert", told), patched(billing, "_owed", notify.Owed()):
        set_up(owner)
        phone = Phone(owner)
        assert phone.press(f"{account.TEAM_BUY}0:team:1") == ""
        row = store.conn().execute(
            "SELECT * FROM payments WHERE user_id = ? AND stars IS NOT NULL", (owner,)).fetchone()
        assert row["stars"] == 2450 and row["group_id"] is None
        assert phone.labels() == [texts.stars_pay_button(2450), texts.TO_PLANS]
        assert phone.checkout(billing._order_id(row), 2450) == (True, None)
        phone.pay(billing._order_id(row), 2450, "charge-t")
        (group,) = store.groups_of(owner)
        assert group.plan == "team" and store.payment(row["id"])["group_id"] == group.group
        assert store.user(owner).plan != "team", "the owner's own plan is apart"
        assert any(texts.GROUP_ADD in json.dumps(json.loads(r["body"]), ensure_ascii=False)
                   for r in store.conn().execute("SELECT body FROM outbox WHERE chat_id = ?",
                                                 (owner,)) if r["body"]), "the link to add it"
