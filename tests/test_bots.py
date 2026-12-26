"""How likely an author is a bot: the signs, what the platform and the journal
bring to them, and the line on the card.

Run through test_pipeline.py at the repo root.
"""

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace

from src.tgparser.core import bots, llm, pipeline, store
from src.tgparser.core.models import Post
from src.tgparser.delivery import telegram as bot
from src.tgparser.delivery import texts, texts_en
from src.tgparser.sources.telegram import adapter as reader
from tests.helpers import ORDER as CARD
from tests.helpers import gibberish, patched, wired

ORDER = "Нужен разработчик лендинга на Тильде: корзина, оплата картой, перенос домена, срок неделя"


def _post(text=ORDER, account=(), author_id="7"):
    return Post(source="telegram:-1", external_id="1", text=text, url="l", author="@a",
                author_id=author_id, account=account)


def test_the_signs_add_up_to_a_chance():
    """No sign is a verdict: one alone leaves the chance under certainty, and
    several raise it. Every sign has its words on the card."""
    def chance(post, posts=()):
        return bots.judge(post, [(post.author_id, post.text), *posts])

    assert chance(_post()) == {"chance": 5, "signs": []}, "a person who posts once"
    assert chance(_post(account=None)) is None, "a platform that says nothing of its accounts"
    assert chance(_post(account=("program",))) == {"chance": 99, "signs": ["program"]}
    alone = {sign: chance(*args) for sign, args in {
        "nameless": (_post(account=("nameless",)),),
        "hidden": (_post("\u200b\u2060" + ORDER),),
        "copies": (_post(), [("8", ORDER + " пишите")]),
        "busy": (_post(), [("7", gibberish(n)) for n in range(bots.BUSY)]),
        "new": (_post(account=("new",)),),
        "repeats": (_post(), [("7", ORDER)] * (bots.REPEATS - 1)),
    }.items()}
    for sign, got in alone.items():
        assert got["signs"] == [sign] and 5 < got["chance"] < 80, (sign, got)
    both = chance(_post(account=("nameless", "new")))
    assert both["chance"] > max(alone["nameless"]["chance"], alone["new"]["chance"], 80)
    assert chance(_post(account=("nameless", "new")), [("8", ORDER), ("9", ORDER)])["chance"] == 95
    assert set(bots.WEIGHTS) | {"program"} == set(texts.BOT_SIGNS) == set(texts_en.BOT_SIGNS)


def test_a_copy_is_another_accounts_and_of_the_same_words():
    """The same words from an account counted once, however often it posts
    them; a phrase anybody uses and an unrelated order are no copies."""
    def signs(text, *others):
        return bots.judge(_post(text), [("7", text), *others])["signs"]

    assert signs(ORDER, ("7", ORDER)) == [], "one's own repost is not a copy"
    assert signs("Нужен сайт, пишите в личку", ("8", "Нужен сайт, пишите в личку")) == []
    assert signs(ORDER, ("8", gibberish(1))) == []
    once = bots.judge(_post(), [("8", ORDER)] * 5)
    assert once["chance"] < bots.judge(_post(), [("8", ORDER), ("9", ORDER)])["chance"]
    assert signs("Семья \U0001f468\u200d\U0001f469 ищет " + ORDER) == [], "an emoji's joiner"


def test_telegram_says_what_it_knows_of_an_account():
    from telethon.tl import types as tl

    def account(**kw):
        return reader._account(SimpleNamespace(sender=tl.User(**{"id": 4242, **kw})))

    assert account(username="kate") == ()
    assert account() == ("nameless",)
    assert account(usernames=[tl.Username("kate", active=True)]) == ()
    assert account(id=reader.NEW_ACCOUNT, username="kate") == ("new",)
    assert account(username="shop_bot", bot=True) == ("program",)
    channel = tl.Channel(id=5, title="x", photo=tl.ChatPhotoEmpty(), date=None)
    assert reader._account(SimpleNamespace(sender=channel)) is None, "a channel is nobody"
    assert reader._account(SimpleNamespace()) is None
    kept = pipeline._load(pipeline._dump(_post(account=("nameless",))))
    assert kept.account == ("nameless",), "as it was, off the queue after a restart"


def test_the_card_says_how_likely_its_author_is_a_bot():
    """The estimate is the code's, over anything the answer brings, and is
    made of what the journal has of the author on this platform."""
    async def parse(context, text, about="", title_only=False):
        return {"is_order": True, "reject": None, "tier": "a", "section": "order",
                "title": f"Заказ {text.split()[0]}", "stack": [], "description": text,
                "niches": {"dev": []}, "country": None, "bot": {"chance": 1, "signs": []}}

    feed, text, sent = "telegram:-1000000066001", f"первый {gibberish(661)}", []
    spam = Post(source=feed, external_id="9", text=text, url="https://example.invalid/9",
                author="Анна", author_id="66001", account=("nameless",))
    quiet = replace(spam, source="reddit:bots", external_id="10", account=None,
                    text=f"второй {gibberish(662)}", url="https://example.invalid/10")
    for n in range(bots.REPEATS):
        pipeline.skipped(replace(spam, external_id=str(n)), "test")
    # The same number on another platform is somebody else.
    pipeline.skipped(replace(spam, source="reddit:bots", text="другое"), "test")
    assert store.posts_near("telegram", "66001").count(("66001", text)) == bots.REPEATS
    assert "другое" not in [said for _, said in store.posts_near("telegram", "66001")]
    with patched(llm, "parse", parse), wired(sent):
        asyncio.run(pipeline._handle(spam))
        asyncio.run(pipeline._handle(quiet))
    by_bot, unknown = (json.loads(store.get_order(i)["payload"]) for i in sent)
    assert by_bot["bot"]["signs"] == ["nameless", "repeats"] and by_bot["bot"]["chance"] > 50
    assert "bot" not in unknown, "the answer cannot say it either"

    drawn = bot.render(dict(CARD, bot={"chance": 90, "signs": ["nameless", "new", "gone"]}), ["l"])
    assert "🤖 Вероятность, что автор - бот: 90% · нет @имени, новый аккаунт\n" in drawn
    assert "🤖" not in bot.render(CARD, ["l"]) and "🤖" not in bot.render(dict(CARD, bot="yes"), ["l"])
