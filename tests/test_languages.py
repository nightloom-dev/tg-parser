"""Two languages: Russian and English, by the reader. Someone new speaks the
language their Telegram is set to; the button on the greeting and in
/settings changes it; a Team group speaks its owner's. What stage 2 wrote
stays Russian whoever reads it, and so does the owner's view.

The walk in test_ux.py holds every English screen to the same rules as the
Russian; this is the rest.

Run through test_pipeline.py at the repo root.
"""

import asyncio
import inspect
import json
import tempfile

from src.tgparser.core import store, users
from src.tgparser.delivery import account, billing, groups, texts, texts_en
from src.tgparser.delivery import telegram as bot
from tests.helpers import (
    MATCHED,
    ORDER,
    Phone,
    flush,
    gibberish,
    nobody,
    other_database,
    patched,
    set_up,
)
from tests.test_team import _said, _team

ID = 7_710_000


def test_someone_new_speaks_the_language_their_telegram_is_set_to():
    for code in (None, "", "ru", "RU", "uk", "be", "kk", "ru-RU"):
        assert users.lang_for(code) == "ru", code
    for code in ("en", "en-US", "de", "pt-br", "es", "zh-hans"):
        assert users.lang_for(code) == "en", code
    assert texts.of("en") is texts_en and texts.of("ru") is texts and texts.of(None) is texts
    assert texts.of("xx") is texts, "a language the bot does not speak is Russian"


def test_every_russian_word_has_its_english():
    """Whatever a user reads has an English twin of the same name, taking
    the same arguments — a screen that asks the reader's words for a name
    the English lacks would fail only for those who read English. The
    owner's view is in Russian whoever reads it (texts.OWNER_ONLY)."""
    def own(module) -> dict:
        return {name: value for name, value in vars(module).items()
                if not name.startswith("_") and not inspect.ismodule(value)
                and not inspect.isclass(value)
                and getattr(value, "__module__", module.__name__) in (module.__name__, None)}

    # Not words: how the module picks a language and what it holds back.
    plumbing = {"of", "OWNER_ONLY", "LANG", "ModuleType"}
    russian = {n: v for n, v in vars(texts).items() if not n.startswith("_")
               and not inspect.ismodule(v) and not inspect.isclass(v)
               and n not in plumbing and n not in texts.OWNER_ONLY
               and (not callable(v) or v.__module__ == texts.__name__)}
    missing = sorted(set(russian) - set(vars(texts_en)))
    assert not missing, missing
    assert not set(own(texts_en)) & texts.OWNER_ONLY, "the owner's view is the Russian module's"
    assert texts.OWNER_ONLY <= set(vars(texts)), "OWNER_ONLY names what there is"
    for name, value in russian.items():
        twin = getattr(texts_en, name)
        assert callable(value) == callable(twin), name
        if callable(value) and name != "plural":
            assert list(inspect.signature(value).parameters) == \
                list(inspect.signature(twin).parameters), name
        if isinstance(value, dict):
            assert set(value) == set(twin), (name, "the same keys")
    # English has one plural, Russian three: one form fewer to give.
    assert texts_en.plural(1, "card", "cards") == "card"
    assert texts_en.plural(21, "card", "cards") == "cards"
    assert texts_en.money(1000) == "$1,000" and texts.money(1000) == "$1 000"


def test_a_newcomer_from_an_english_telegram_is_answered_in_english():
    with nobody(ID + 1, ID + 2):
        phone = Phone(ID + 1, "Ann", lang="en-GB")
        (greeting,) = phone.send("/start")
        user = store.user(ID + 1)
        assert user.lang == "en"
        assert greeting == account.render(user, account.WIZARD, "hi")[0]
        assert "Hi!" in greeting and "Привет" not in greeting
        assert phone.labels() == [texts_en.START, texts_en.LANG_BUTTON]
        assert phone.menus == [], "their app's language gives them the English menu already"
        # Before /start, a command is answered in their app's language too.
        other = Phone(ID + 2, "Bob", lang="de")
        assert other.send("/me") == [texts_en.NOT_SET_UP]
        assert other.labels() == [texts_en.START]
        assert store.user(ID + 2) is None, "a command alone makes nobody a user"


def test_the_language_button_changes_every_screen_and_the_menu():
    with nobody(ID + 3):
        phone = Phone(ID + 3, "Ann", lang="en")
        phone.send("/start")
        # On the greeting: the greeting again, in the other language.
        assert phone.tap(texts_en.LANG_BUTTON) == texts.LANG_SET
        assert store.user(ID + 3).lang == "ru"
        assert phone.labels() == [texts.START, texts.LANG_BUTTON]
        assert "Привет" in phone.text()
        assert phone.menus[-1] == (ID + 3, list(texts.COMMANDS)), \
            "their chat's own menu, in the language they chose over their app's"
        phone.tap(texts.START)
        assert "Шаг 1 из 3" in phone.text()

        set_up(ID + 3)
        phone.send("/settings")
        assert phone.text().startswith(texts.MENU_HEAD)
        assert phone.tap(texts.LANG_BUTTON) == texts_en.LANG_SET
        assert store.user(ID + 3).lang == "en"
        assert phone.text().startswith(texts_en.MENU_HEAD), "the menu, now in English"
        assert texts_en.LANG_BUTTON in phone.labels() and texts_en.PAUSE in phone.labels()
        assert phone.menus[-1] == (ID + 3, None), \
            "back to their app's language: their chat's own menu is gone, so the menu " \
            "by language, which a change of the commands keeps up to date, is theirs again"
        assert phone.send("/pause") == [texts_en.PAUSED]
        assert phone.send("/resume") == [texts_en.RESUMED]
        # A button of a screen drawn before the change answers in the words
        # they speak now.
        assert phone.press("u:e:lang:xx") == texts_en.STALE


def test_an_older_user_keeps_russian_and_gets_their_menu_in_it():
    """Everyone who used the bot before it spoke English speaks Russian, and
    their app may be set to English — or say no language at all — whose
    menu is the English one now: their chat gets its own, in Russian, once,
    on the first message after a start."""
    with nobody(ID + 4, ID + 12, ID + 13):
        for user_id in (ID + 4, ID + 12, ID + 13):
            store.join(user_id, "Old")
            set_up(user_id)
        phone = Phone(ID + 4, "Old", lang="en")
        assert phone.send("/pause") == [texts.PAUSED]
        assert store.user(ID + 4).lang == "ru"
        assert phone.menus == [(ID + 4, list(texts.COMMANDS))]
        phone.send("/resume")
        assert len(phone.menus) == 1, "once a run"
        silent = Phone(ID + 12, "Old")
        silent.send("/me")
        assert silent.menus == [(ID + 12, list(texts.COMMANDS))], \
            "an app that names no language is shown the default menu, the English one"
        same = Phone(ID + 13, "Old", lang="uk")
        same.send("/me")
        assert same.menus == [], "an app in Ukrainian is shown the Russian menu already"


def test_the_command_menu_of_an_admin_is_in_their_language():
    published = {}

    async def set_my_commands(commands, scope=None, language_code=None):
        published[getattr(scope, "chat_id", None), language_code] = commands

    import types
    real = store.user

    def user(user_id: int):
        # The admin, as one who chose English; nobody else's record changes.
        return users.User(id=7, lang="en") if user_id == 7 else real(user_id)

    with patched(store, "user", user), \
            patched(bot, "bot", types.SimpleNamespace(set_my_commands=set_my_commands)):
        asyncio.run(bot._publish_commands())
    own = published[7, None]
    assert [c.description for c in own][:len(texts_en.COMMANDS)] == \
        [d for _, d in texts_en.COMMANDS]
    assert [c.command for c in own][len(texts_en.COMMANDS):] == \
        [n for n, _ in bot.ADMIN_COMMANDS], "and the admin's commands, in Russian"


def test_help_is_in_the_reader_s_language_and_the_owner_s_part_in_russian():
    english = bot.help_text(admin=False, t=texts_en)
    assert "/settings" in english and "Что я умею" not in english
    for name, _ in texts_en.COMMANDS:
        assert f"/{name}" in english
    admin = bot.help_text(admin=True, t=texts_en)
    assert admin.startswith(english) and "Админ-команды" in admin
    with nobody(ID + 5):
        phone = Phone(ID + 5, "Ann", lang="en")
        phone.send("/start")
        (said,) = phone.send("/help")
        assert said == bot.help_text(admin=False, t=texts_en)


def test_a_card_is_framed_in_its_reader_s_language():
    """The frame — the section, the budget's words, the niche, the buttons,
    the clock — is the reader's; what stage 2 wrote is Russian for all."""
    with nobody(ID + 6, ID + 7):
        set_up(ID + 6)
        set_up(ID + 7)
        store.set_lang(ID + 7, "en")
        payload = dict(ORDER, **dict(MATCHED, niches={"design": ["brand"]}),
                       title="Заказ на двоих", budget=None, budget_usd=None,
                       source="telegram:-1007710")
        order_id = store.insert_order(f"lang {gibberish(20)}", payload, ["https://t.me/x/1"])
        asyncio.run(bot.deliver(order_id, payload, ["https://t.me/x/1"]))
        cards = {chat: (text, markup) for chat, text, markup in flush()
                 if chat in (ID + 6, ID + 7)}
        russian, english = cards[ID + 6][0], cards[ID + 7][0]
        keyboard = cards[ID + 7][1]
        assert texts.NO_BUDGET in russian and texts_en.NO_BUDGET in english
        assert "Логотипы и фирменный стиль" in russian and "Logos and branding" in english
        assert "Заказ на двоих" in english, "the title stage 2 wrote, as it wrote it"
        labels = [b.text for row in keyboard.inline_keyboard for b in row]
        assert labels == [texts_en.POST_BUTTON, texts_en.PITCH_BUTTON]
        # A tap is answered in the tapper's words.
        phone = Phone(ID + 7, "Ann", lang="en")
        row = store.conn().execute(
            "SELECT message_id FROM deliveries WHERE order_id = ? AND chat_id = ?",
            (order_id, ID + 7)).fetchone()
        assert phone.press(f"pitch:{order_id}:1", row[0]) == texts_en.PITCH_ON


def test_notices_are_in_their_reader_s_language():
    """What the outbox carries is written when it is queued: in the language
    of whoever it is for, buttons and all."""
    with nobody(ID + 8):
        set_up(ID + 8)
        store.set_lang(ID + 8, "en")
        user = store.user(ID + 8)
        body = billing._paid(user)
        assert body["text"] == texts_en.paid_notice(user)
        assert [b["text"] for row in body["markup"]["inline_keyboard"] for b in row] == \
            [texts_en.SETTINGS]
        ended = billing.message(texts_en.ended_notice("plus"), t=texts_en)
        assert ended["markup"]["inline_keyboard"][0][0]["text"] == texts_en.TARIFF


def test_a_group_speaks_its_owner_s_language():
    """A Team group is made in its owner's language and follows it: its
    notices, its «I'll take it». Its screens in the DM are read in the words
    of whoever opened them, and have no language of their own to change."""
    owner, chat = ID + 9, -1_007_710_009
    with _team(owner, chats=(chat,)):
        store.join(owner, "Owner", lang="en")
        set_up(owner)
        payment = store.payment_open(owner, "team", 1, users.PRICES[("team", 1)])
        paid = store.pay(payment, billing._paid, "test")
        assert paid.lang == "en", "made in its owner's language"
        notice = json.loads(store.conn().execute(
            "SELECT body FROM outbox WHERE chat_id = ? ORDER BY id DESC", (owner,)
        ).fetchone()[0])
        assert notice["text"] == texts_en.team_paid_notice(paid)
        bound = store.group_bind(store.group_token(paid.group), chat, "Studio", groups._bound)
        assert bound.lang == "en"
        store.set_lang(owner, "ru")
        assert store.group(paid.group).lang == "ru", "and follows it when it changes"
        store.set_lang(owner, "en")
        # The group's card: «I'll take it», in the group's words.
        payload = dict(ORDER, **MATCHED, title="Заказ группы", source="telegram:-1007711")
        order_id = store.insert_order(f"lang group {gibberish(20)}", payload, ["l"])
        _, markup = bot._card(order_id, store.get_order(order_id), chat)
        assert markup.inline_keyboard[-1][0].text == texts_en.TAKE_BUTTON
        # Its screens in the DM: in the words of whoever opened them, with no
        # button of a language — a forged one is a button that is no longer.
        group = store.group(paid.group)
        screen, keyboard = account.render(group, account.EDIT, "menu", "ru")
        assert screen.startswith("<b>👥 Группа «Studio»</b>"), screen
        assert account.render(group, account.EDIT, "menu", "en")[0].startswith(
            "<b>👥 Group “Studio”</b>")
        labels = [b.text for row in keyboard.inline_keyboard for b in row]
        assert texts.LANG_BUTTON not in labels and texts_en.LANG_BUTTON not in labels
        try:
            account.apply(group, f"u:g{group.group}:lang:ru")
        except account._Stale:
            pass
        else:
            raise AssertionError("a group's language is its owner's to change")
        assert store.group(paid.group).lang == "en"


def test_a_language_is_one_the_bot_speaks_and_a_change_says_so():
    with nobody(ID + 10, ID + 11):
        store.join(ID + 10, "Owner")
        assert store.user(ID + 10).lang == "ru", "Russian unless told otherwise"
        assert store.set_lang(ID + 10, "en") and not store.set_lang(ID + 10, "en"), \
            "a change says whether it was one"
        assert store.join(ID + 10, "Owner", lang="ru").lang == "en", \
            "a user keeps theirs whatever /start brings"
        assert store.join(ID + 11, "New", lang="xx").lang == "ru", \
            "someone new in a language the bot does not speak is spoken to in Russian"
        try:
            store.set_lang(ID + 10, "xx")
        except ValueError:
            pass
        else:
            raise AssertionError("a change is only to a language the bot speaks")


def test_someone_new_by_a_tap_or_a_word_gets_their_menu_too():
    """Whichever update makes someone a user — /start, a tap of the setup's
    button, /settings, a word — one whose app names no language is spoken to
    in Russian under the default menu, the English one: their chat gets its
    own, in Russian."""
    with nobody(ID + 14, ID + 15, ID + 16):
        tapped = Phone(ID + 14, "Ann")
        tapped.send("/me")
        assert store.user(ID + 14) is None and tapped.menus == []
        tapped.tap(texts.START)
        assert store.user(ID + 14).lang == "ru"
        assert tapped.menus == [(ID + 14, list(texts.COMMANDS))]
        for user_id, said in ((ID + 15, "/settings"), (ID + 16, "привет")):
            phone = Phone(user_id, "Bob")
            phone.send(said)
            assert phone.menus == [(user_id, list(texts.COMMANDS))], said


def test_what_only_admins_may_is_refused_in_the_reader_s_language():
    """A refusal is read by whoever is not an admin, so it is in their
    words, not the owner's; so is /support, a user or not."""
    with nobody(ID + 17):
        phone = Phone(ID + 17, "Ann", lang="en")
        assert phone.send("/status") == [texts_en.ADMIN_ONLY]
        assert phone.send("/support") == [account.support(None, True, texts_en)[0]]
        assert store.user(ID + 17) is None
        assert Phone(ID + 17, "Ann", lang="ru").send("/status") == [texts.ADMIN_ONLY]
        payload = dict(ORDER, **MATCHED, title="Заказ спамера", source="telegram:-1007712",
                       author={"key": "telegram:7710017", "name": "@spam"})
        order_id = store.insert_order(f"lang ban {gibberish(20)}", payload, ["l"])
        assert phone.press(f"ban:{order_id}:1") == texts_en.BAN_ADMINS_ONLY
        assert store.blocked("telegram:7710017") is None


def test_a_team_s_notices_are_in_its_owner_s_language():
    """Bound, removed, ending and ended: every notice of a group, to its
    owner and to its chat, is in the group's language, its owner's — and a
    person's own plan's end in theirs."""
    owner, chat = ID + 18, -1_007_710_018
    with _team(owner, chats=(chat,)), patched(billing, "poke", lambda: None), \
            patched(groups, "poke", lambda: None):
        store.join(owner, "Owner", lang="en")
        set_up(owner)
        payment = store.payment_open(owner, "team", 1, users.PRICES[("team", 1)])
        paid = store.pay(payment, billing._paid, "test")
        bound = store.group_bind(store.group_token(paid.group), chat, "Studio", groups._bound)
        assert texts_en.group_bound_notice(bound) in _said(owner)
        removed = groups.flags(chat, False, False)
        assert texts_en.group_removed_notice(removed) in _said(owner)
        groups.flags(chat, True, True)
        store.set_group_plan(bound.group, "team", store.now() + billing.REMIND // 2)
        asyncio.run(billing.check())
        assert texts_en.group_ending_notice(store.group(bound.group)) in _said(owner)
        store.set_group_plan(bound.group, "team", store.now() - 5)
        asyncio.run(billing.check())
        assert texts_en.group_ended_notice(store.group(bound.group)) in _said(owner)
        assert texts_en.GROUP_ENDED in _said(chat), "the group is told in its language too"
        store.set_plan(owner, "plus", store.now() - 5)
        asyncio.run(billing.check())
        assert texts_en.ended_notice("plus") in _said(owner)


def test_everyone_from_before_the_languages_speaks_russian():
    """A database from before the bot spoke English gets the column on
    start, and everyone in it — users and groups — speaks Russian."""
    with tempfile.TemporaryDirectory() as tmp:
        path = f"{tmp}/old.db"
        with other_database(path):
            store.join(1, "Old", lang="en")
            store.conn().execute("ALTER TABLE users DROP COLUMN lang")
            store.conn().execute("ALTER TABLE groups DROP COLUMN lang")
            store.conn().commit()
        with other_database(path):
            assert store.user(1).lang == "ru"
            assert "lang" in {row[1] for row in store.conn().execute("PRAGMA table_info(groups)")}
