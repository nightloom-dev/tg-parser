"""Two languages: every word a user reads has its English beside the Russian,
and what is written is in its reader's language (docs/bot.md, Languages)."""

import ast
import asyncio
import inspect
import json
import pathlib
import re

from src.tgparser.core import niches, pipeline, store, users
from src.tgparser.core.config import cfg
from src.tgparser.delivery import account, billing, texts, texts_en
from src.tgparser.delivery import telegram as bot
from tests import test_team as team
from tests import test_ux as ux
from tests.helpers import Phone, flush, nobody, patched, set_up

_CYRILLIC = re.compile("[а-яёА-ЯЁ]")
_DASH = re.compile("[\u2014\u2013]")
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
    """Nor a long dash or a middle one: the bot writes a plain hyphen in
    both languages (tests/test_ux.py, NEVER)."""
    for n, line in enumerate(pathlib.Path(texts_en.__file__).read_text("utf-8").split("\n"), 1):
        assert not _CYRILLIC.search(line), f"texts_en.py:{n}: {line.strip()[:60]}"
        assert not _DASH.search(line), f"texts_en.py:{n}: {line.strip()[:60]}"


def test_every_niche_and_country_is_named_in_english():
    for niche in niches.CATALOG:
        for key in (niche.key, *(sub.key for sub in niche.subs)):
            assert texts_en.NICHE_NAMES.get(key), f"no English name for the niche {key}"
    for market in users.MARKETS:
        assert texts_en.MARKET_NAMES.get(market.country), f"no English name for {market.country}"
    for region in users.REGIONS:
        assert texts_en.REGION_NAMES.get(region.key), f"no English name for {region.key}"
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

    async def published(user_id: int) -> None:
        menus.append((user_id, store.user(user_id).lang))

    with nobody(9304), patched(account, "menu", published):
        set_up(9304)
        phone = Phone(9304)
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

        # What stage 2 wrote for the card is in its reader's language too:
        # the English it wrote beside the Russian, through the outbox.
        words = {"title": ("Бот для магазина", "A bot for a shop"),
                 "description": ("Сделать бота с оплатой.", "Build a bot that takes payments."),
                 "budget": ("$300 за бота", "$300 per bot"),
                 "red_flags": (["нет ТЗ"], ["no spec"])}
        both = dict(payload, budget_usd=300, **{k: ru_ for k, (ru_, _) in words.items()},
                    **{k + "_en": en_ for k, (_, en_) in words.items()})
        order_id = store.insert_order("lang fixture 2", both, ["https://t.me/chat/2"])
        asyncio.run(bot.deliver(order_id, both, ["https://t.me/chat/2"]))
        cards = {chat: text for chat, text, _ in flush() if chat in (ru, en)}
        for chat, side in ((ru, 0), (en, 1)):
            for key, pair in words.items():
                shown = pair[side][0] if key == "red_flags" else pair[side]
                hidden = pair[1 - side][0] if key == "red_flags" else pair[1 - side]
                assert shown in cards[chat], (chat, key, cards[chat])
                assert hidden not in cards[chat], (chat, key, cards[chat])

        # An order stored before stage 2 wrote English keeps its Russian, and
        # an English budget does not bring back one facts.read found none in.
        with texts.use("en"):
            old = bot.render(dict(both, title_en=None, description_en=None), [])
            assert "Бот для магазина" in old and "Сделать бота с оплатой." in old
            assert "A bot for a shop" not in old and "$300 per bot" in old
            unpaid = bot.render(dict(both, budget=None, budget_usd=None), [])
            assert "per bot" not in unpaid and texts_en.NO_BUDGET in unpaid, unpaid
            # A title stage 2 wrote in English alone is a title all the same.
            only_en = bot.render(dict(both, title=None), [])
            assert only_en.startswith("<b>A bot for a shop</b>\n"), only_en

        # A card made of the post's own words is those words for everyone,
        # whatever English the model wrote with no Russian beside it.
        hollow = {"tier": "a", "section": "order", "niches": {"dev": ["bots"]},
                  "title_en": "Model's title", "description_en": "Model's words."}
        pipeline._from_text(hollow, "Need a Telegram bot\nFor my shop, $300")
        with texts.use("en"):
            card = bot.render(hollow, [])
        assert card.startswith("<b>Need a Telegram bot</b>\n") and "Model's" not in card, card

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


def test_what_the_walk_does_not_reach_is_in_english_too():
    """A promo code from its button to the invoice, a week of a plan, and the
    answer to an admin's command."""
    with nobody(9306):
        set_up(9306)
        store.set_plan(9306, "free")
        store.set_lang(9306, "en")
        store.promo_set("LANGS", 50, 5, store.now() + 3600)
        phone, seen = Phone(9306, lang="en"), []

        def look() -> None:
            seen.extend([phone.text(), phone.toasts[-1] if phone.toasts else "", *(
                label for label in phone.labels() if label != texts.language_button("en"))])

        with texts.use("en"):
            code, week = texts.CODE_BUTTON, texts.buy_button("plus", 0)
            ask, none = texts.CODE_ASK, texts.CODE_UNKNOWN
            plus, halved = texts.plan_button("plus"), store.promo_code("LANGS", but=9306)
            half = texts.plan_button("plus", halved)
        phone.send("/tariff")
        look()
        phone.tap(plus)
        assert week in phone.labels() and "1 week" in week, phone.labels()
        look()
        phone.tap(code)
        look()
        assert phone.text() == ask and phone.send("what?", reply_to=ask) == [none]
        look()
        phone.send("langs", reply_to=none)
        look()
        phone.tap(half)
        look()
        seen += [*phone.send("/stats"), *phone.send("/promo")]
        assert seen[-1] == texts_en.ADMIN_ONLY
        for said in seen:
            assert not _CYRILLIC.search(said) and not _DASH.search(said), said
        with store.conn() as db:
            db.execute("DELETE FROM promo_codes WHERE code = 'LANGS'")


def test_every_screen_in_english_is_held_to_the_bar():
    """The walk through every screen (tests/test_ux.py), by people whose
    Telegram is in English: the rules that are not about Russian words hold,
    and nothing the bot itself says to them is left in Russian — which is
    what a text written in a handler, past texts.py, would be."""
    with texts.use("en"):
        shots = ux.walk("en")
        ux.test_every_message_is_one_telegram_takes("en")
        ux.test_a_row_of_buttons_fits_a_phone("en")
        ux.test_no_answer_in_the_dm_is_a_dead_end("en")
        ux.test_a_toast_is_one_line_and_a_window_a_sentence("en")
    assert len(shots) == len(ux.walk()), "the same walk, screen for screen"
    russian = texts.language_button("en")
    for shot in ux._users_own("en"):
        # A card quotes its post and names its feed, and stage 2 words its
        # title: those are Russian whoever reads them.
        if shot.kind in (ux.CARD, ux.NEWS):
            continue
        for said in (shot.text, shot.toast or "", *shot.labels):
            assert said == russian or not _CYRILLIC.search(said), (shot.name, said)
            assert not _DASH.search(said), (shot.name, said)
