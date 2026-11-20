"""Two languages: every word a user reads has its English beside the Russian,
and what is written is in its reader's language (docs/bot.md, Languages)."""

import ast
import asyncio
import inspect
import json
import pathlib
import re

from src.tgparser.core import niches, store, users
from src.tgparser.core.config import cfg
from src.tgparser.delivery import account, billing, texts, texts_en
from src.tgparser.delivery import telegram as bot
from tests import test_team as team
from tests import test_ux as ux
from tests.helpers import Phone, flush, nobody, patched, set_up

_CYRILLIC = re.compile("[а-яёА-ЯЁ]")
_WORD = re.compile("[а-яёА-ЯЁ]+")
_SOURCE = pathlib.Path(texts.__file__)
# What only the owner reads stays Russian: from the first mark to the second,
# and the language's own names after the third.
_OWNER = ("# --- the owner's view", "# --- the command menu and /help")
_LANGUAGE = "# --- the language"


def _line(lines: list[str], mark: str) -> int:
    return next(i for i, line in enumerate(lines, 1) if line.startswith(mark))


def _worded() -> dict[str, ast.AST]:
    """Every name of texts.py a user reads words under: its functions, and
    the constants with Russian in them — outside the owner's sections."""
    source = _SOURCE.read_text(encoding="utf-8")
    lines = source.split("\n")
    owner = range(_line(lines, _OWNER[0]), _line(lines, _OWNER[1]))
    end = _line(lines, _LANGUAGE)
    found: dict[str, ast.AST] = {}
    for node in ast.parse(source).body:
        if node.lineno in owner or node.lineno >= end:
            continue
        if isinstance(node, ast.FunctionDef):
            found[node.name] = node
        elif isinstance(node, ast.Assign | ast.AnnAssign):
            target = node.targets[0] if isinstance(node, ast.Assign) else node.target
            if isinstance(target, ast.Name) and any(
                    isinstance(part, ast.Constant) and isinstance(part.value, str)
                    and _CYRILLIC.search(part.value) for part in ast.walk(node)):
                found[target.id] = node
    return {name: node for name, node in found.items() if not name.startswith("_")}


def test_every_word_a_user_reads_has_its_english():
    russian = vars(texts)
    for name, node in _worded().items():
        assert name in vars(texts_en), f"texts_en.py has no {name}"
        ru, en = russian[name], getattr(texts_en, name)
        if isinstance(node, ast.FunctionDef):
            assert inspect.signature(ru) == inspect.signature(en), \
                f"{name}: {inspect.signature(en)} is not {inspect.signature(ru)}"
        elif isinstance(ru, dict):
            assert isinstance(en, dict) and list(ru) == list(en), f"{name}: other keys"
        elif isinstance(ru, tuple):
            assert isinstance(en, tuple) and len(ru) == len(en), f"{name}: another length"
        else:
            assert type(ru) is type(en), f"{name}: {type(en).__name__}"


def test_the_english_has_no_russian_in_it():
    """Nor a hyphen standing for a dash: the bot writes «—» in both
    languages (tests/test_ux.py, NEVER)."""
    source = pathlib.Path(texts_en.__file__).read_text("utf-8")
    for n, line in enumerate(source.split("\n"), 1):
        assert not _CYRILLIC.search(line), f"texts_en.py:{n}: {line.strip()[:60]}"
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            assert " - " not in node.value, f"texts_en.py:{node.lineno}: {node.value[:60]}"


def test_every_niche_and_country_is_named_in_english():
    for niche in niches.CATALOG:
        for key in (niche.key, *(sub.key for sub in niche.subs)):
            assert texts_en.NICHE_NAMES.get(key), f"no English name for the niche {key}"
    for market in users.MARKETS:
        assert texts_en.MARKET_NAMES.get(market.country), f"no English name for {market.country}"
    assert texts_en.niche_label("dev", "bots") == texts_en.NICHE_NAMES["bots"]
    assert texts_en.niche_label("gone") == "gone", "a key the catalog lost is drawn as it is"


def test_a_new_user_is_written_to_in_the_language_of_their_telegram():
    with nobody(9301, 9302, 9303):
        for user_id, telegram, lang in ((9301, "en", "en"), (9302, "uk", "ru"), (9303, None, "ru")):
            phone = Phone(user_id, lang=telegram)
            phone.send("/start")
            assert store.user(user_id).lang == lang, telegram
            words = texts_en if lang == "en" else texts
            assert phone.sent[-1] == vars(words)["greeting"](), telegram
            assert phone.labels() == [vars(words)["START"], texts.language_button(lang)], \
                "the other language is a tap away, named in its own words"
    assert account.speaks("pt-BR") == "en" and account.speaks("ru-RU") == "ru"


def test_a_tap_switches_the_language_there_and_then():
    menus: list[tuple[int, str]] = []

    async def published(user_id: int, code: str | None = None) -> None:
        menus.append((user_id, store.user(user_id).lang))

    with nobody(9304), patched(account, "menu", published):
        set_up(9304)
        # An app in Russian: the menu by language is theirs until they switch.
        phone = Phone(9304, lang="ru")
        phone.send("/settings")
        assert vars(texts)["MENU_HEAD"] in phone.text()
        assert phone.tap(texts.language_button("ru")) == texts_en.LANG_SET, \
            "the tap is answered in the language it asked for"
        assert store.user(9304).lang == "en" and menus == [(9304, "en")]
        assert texts_en.MENU_HEAD in phone.text() and phone.labels()[-2:] == [
            texts.language_button("en"), texts_en.PAUSE], "and so is the screen under it"
        phone.send("/tariff")
        assert texts_en.TARIFF in phone.text() and texts_en.TO_MENU in phone.labels()

        phone.send("/settings")
        assert phone.tap(texts.language_button("en")) == vars(texts)["LANG_SET"]
        assert store.user(9304).lang == "ru" and vars(texts)["MENU_HEAD"] in phone.text()
        assert menus[-1] == (9304, "ru")
        assert phone.press(f"{account.PREFIX}{account.EDIT}:lang:xx") == vars(texts)["STALE"], \
            "a language the bot has no words in is no button of its"


def _labels(markup) -> list[str]:
    return [button.text for row in markup.inline_keyboard for button in row]


def test_a_card_and_a_notice_are_in_their_reader_s_language():
    ru, en = 9305, 9306
    with nobody(ru, en), patched(cfg, "dry_run", False):
        set_up(ru)
        set_up(en)
        store.set_lang(en, "en")
        payload = {"tier": "a", "section": "order", "niches": {"dev": ["bots"]},
                   "title": "A bot for a shop"}
        order_id = store.insert_order("lang fixture", payload, ["https://t.me/chat/1"])
        asyncio.run(bot.deliver(order_id, payload, ["https://t.me/chat/1"]))
        cards = {chat: (text, markup) for chat, text, markup in flush() if chat in (ru, en)}
        for chat, words in ((ru, texts), (en, texts_en)):
            text, markup = cards[chat]
            assert vars(words)["niche_label"]("dev", "bots") in text, "the niche"
            assert vars(words)["NO_BUDGET"] in text, "the card's own words"
            assert vars(words)["PITCH_BUTTON"] in _labels(markup), "and its buttons"

        # A notice the billing loop queues, with no update around it to say
        # whose language: its reader's.
        now = store.now()
        for chat in (ru, en):
            store.set_plan(chat, "plus", now - 1)
        asyncio.run(billing.check(now))
        said = {chat: [json.loads(r["body"])["text"] for r in store.conn().execute(
            "SELECT body FROM outbox WHERE chat_id = ? AND body IS NOT NULL ORDER BY id",
            (chat,))] for chat in (ru, en)}
        assert said[ru][-1] == vars(texts)["ended_notice"]("plus")
        assert said[en][-1] == texts_en.ended_notice("plus")


def test_a_group_reads_its_owner_s_language():
    owner, chat = 9307, -1009307
    with team._team(owner, chats=(chat,)):
        set_up(owner)
        store.set_lang(owner, "en")
        group = team._bound(owner, chat)
        assert group.lang == "en"
        assert store.lang(9308, chat) == "en" and store.lang(9308) == "ru", \
            "someone there the bot never met is answered in the group's language"
        payload = {"tier": "a", "section": "order", "niches": {"dev": []}, "title": "A bot"}
        order_id = store.insert_order("lang group fixture", payload, ["https://t.me/chat/2"])
        row = store.conn().execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        text, markup = bot._card(order_id, row, chat)
        assert texts_en.TAKE_BUTTON in _labels(markup) and texts_en.NO_BUDGET in text
        store.set_lang(owner, "ru")
        assert vars(texts)["TAKE_BUTTON"] in _labels(bot._card(order_id, row, chat)[1]), \
            "and in the other once the owner switches"


def _data_words() -> set[str]:
    """The Russian an English reader is shown all the same: what stage 2
    wrote and the post's own words, the feeds' titles, people's names."""
    found: set[str] = set()

    def take(value) -> None:
        if isinstance(value, str):
            found.update(_WORD.findall(value))
        elif isinstance(value, dict):
            for item in value.values():
                take(item)
        elif isinstance(value, list | tuple):
            for item in value:
                take(item)

    take([ux.POSTS, ux.FEEDS, ["Анна", "Борис", "Вера", "Галина", "Спамер", "Готовый"]])
    return found


def test_every_screen_in_english_is_held_to_the_bar():
    """The walk through every screen (tests/test_ux.py), by people whose
    Telegram is in English: the rules that are not about Russian words hold,
    and nothing the bot itself says to them is left in Russian — which is
    what a text written in a handler, past texts.py, would be, or one read
    where no update or reader says whose language it is: the bot runs with
    none lent by the check (helpers.run). A card's frame is the bot's too;
    the Russian on it is stage 2's, the post's, a feed's title or a name."""
    with texts.use("en"):
        shots = ux.walk("en")
        ux.test_every_message_is_one_telegram_takes("en")
        ux.test_a_row_of_buttons_fits_a_phone("en")
        ux.test_no_answer_in_the_dm_is_a_dead_end("en")
        ux.test_a_toast_is_one_line_and_a_window_a_sentence("en")
    assert len(shots) == len(ux.walk()), "the same walk, screen for screen"
    russian, data = texts.language_button("en"), _data_words()
    assert any(shot.kind == ux.CARD for shot in ux._users_own("en"))
    for shot in ux._users_own("en"):
        for said in (shot.text, shot.toast or "", *shot.labels):
            if said == russian:
                continue
            # A gist cut short ends in part of a word of the post, and «…».
            cut = set(re.findall(_WORD.pattern + "(?=…)", said))
            for word in _WORD.findall(said):
                assert word in data or word in cut and any(w.startswith(word) for w in data), \
                    (shot.name, word, said)
            if shot.kind not in (ux.CARD, ux.NEWS):
                # A card quotes its post as it was posted, dashes and all.
                assert " - " not in said, (shot.name, "a dash is «—»", said)


def test_what_only_admins_may_is_refused_in_the_reader_s_language():
    """A refusal of what only admins may is read by someone who is not one:
    in their words, not the owner's — and nothing the admins would be told
    of the card reaches them first."""
    with nobody(9311, 9312):
        phone = Phone(9311, lang="en")
        assert phone.send("/status") == [texts_en.ADMIN_ONLY]
        payload = {"tier": "a", "section": "order", "niches": {"dev": []}, "title": "A bot",
                   "author": {"key": "telegram:9311", "name": "@spam"}}
        order_id = store.insert_order("lang ban fixture", payload, ["https://t.me/chat/3"])
        assert phone.press(f"ban:{order_id}:1") == texts_en.BAN_ADMINS_ONLY
        assert phone.press("ban:424242424:1") == texts_en.BAN_ADMINS_ONLY, \
            "an order no longer kept is the admins' to hear of"
        assert store.blocked("telegram:9311") is None
        assert Phone(9312, lang="ru").send("/status") == [vars(texts)["ADMIN_ONLY"]]


def test_the_command_menu_is_their_language_whatever_their_app_s():
    """The menu by language is English but for apps in Russian, Ukrainian,
    Belarusian or Kazakh. Whoever reads the other gets a menu of their own
    chat, once a run, after their first message or tap — whichever update
    made them a user — and loses it once the two are the same again, so a
    command added later reaches them."""
    ids = range(9313, 9320)
    with nobody(*ids):
        account._menus.difference_update(ids)
        ru, en = vars(texts)["COMMANDS"], texts_en.COMMANDS
        older = Phone(9313, lang="en")
        store.join(9313, "Old")
        set_up(9313)
        older.send("/me")
        older.send("/pause")
        assert older.menus == [(9313, list(ru))], "an older user, in Russian, once a run"
        silent = Phone(9314)
        silent.send("/me")
        silent.tap(vars(texts)["START"])
        assert store.user(9314).lang == "ru" and silent.menus == [(9314, list(ru))], \
            "someone new whose app names no language, made a user by a tap"
        same = Phone(9315, lang="uk")
        same.send("/start")
        assert same.menus == [], "an app in Ukrainian is shown the Russian menu already"

        english = Phone(9316, lang="en")
        english.send("/start")
        assert english.menus == [(9316, None)], \
            "one from before the default list was English is taken away"
        english.send("/settings")
        english.tap(texts.language_button("en"))
        assert store.user(9316).lang == "ru" and english.menus[-1] == (9316, list(ru))
        english.send("/settings")
        english.tap(texts.language_button("ru"))
        assert store.user(9316).lang == "en" and english.menus[-1] == (9316, None), \
            "back to their app's language: their chat's own menu is gone"
        assert account.menu_lang(None) == "en" and account.speaks(None) == "ru", \
            "an app that says nothing is written to in Russian under the English menu"
        assert en != ru
