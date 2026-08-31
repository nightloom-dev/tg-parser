"""Self-check: dedup, rendering, claim atomicity, thread fan-out.

    uv run python test_pipeline.py
"""

import os

os.environ.update(
    TG_API_ID="1", TG_API_HASH="x", TG_SESSION="",
    BOT_TOKEN="123456:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw",
    ADMIN_IDS="7", LLM_API_KEY="x", DB_PATH=":memory:",
)

import asyncio  # noqa: E402

from src.tgparser import bot, db, llm, pipeline, reader  # noqa: E402

db.connect()

ORDER = {
    "role": "Backend-разработчик",
    "stack": ["Python", "FastAPI", "PostgreSQL"],
    "budget": "1500$",
    "description": "Нужно допилить REST API интернет-магазина и покрыть тестами.",
    "red_flags": ["сроки не названы"],
    "client": "@someclient",
}
# Same order, reworded the way a repost actually is.
REPOST = dict(ORDER, description="Требуется доработать REST API магазина и написать тесты.")
OTHER = {"role": "UI/UX дизайнер", "stack": ["Figma"], "description": "Редизайн лендинга клиники."}

# The two shapes that used to slip through: an ad with no code in it at all, and
# a roundup where one entry happens to name a dev-adjacent role.
BLAST = """Специалист по WhatsApp-рассылкам
1 месяц стажировочный - зп 60 тыс + премии от 10 тыс.
Ищется специалист в команду для долгосрочной WhatsApp-рассылки."""
REAL = """Нужен телеграм-бот на python с оплатой через юкассу, бюджет 40к, срок 2 недели."""


def test_dedup():
    a, b, c = (pipeline.normalize(x) for x in (ORDER, REPOST, OTHER))
    assert a and "backend" in a and "фигма" not in a
    oid = db.insert_order(a, ORDER, ["https://t.me/chat1/10"])
    assert pipeline.find_duplicate(b) == oid, "reworded repost must collapse into the original"
    assert pipeline.find_duplicate(c) is None, "an unrelated order must not collapse"


def test_append_link():
    oid = db.insert_order("unique fingerprint alpha", ORDER, ["https://t.me/a/1"])
    assert db.append_link(oid, "https://t.me/b/2") == ["https://t.me/a/1", "https://t.me/b/2"]
    assert db.append_link(oid, "https://t.me/b/2") is None, "same link must not be added twice"


def test_claim_is_atomic():
    assert db.claim(-1001, 55) is True
    assert db.claim(-1001, 55) is False, "a message must never be processed twice"
    assert db.claim(-1001, 56) is True


def test_join_throttle():
    assert db.joins_today() == 0
    for i in range(3):
        db.add_source(-500 - i, f"joined {i}", None, "live")
    # Public sources are polled, never joined, so they must not consume the quota.
    for i in range(20):
        db.add_source(-900 - i, f"public {i}", f"pub{i}", "poll")
    assert db.joins_today() == 3


def test_ref_parsing():
    assert reader._parse_ref("https://t.me/+AbCdEf") == ("invite", "AbCdEf")
    assert reader._parse_ref("t.me/joinchat/XyZ") == ("invite", "XyZ")
    assert reader._parse_ref("http://telegram.me/py_jobs/") == ("ref", "py_jobs")
    assert reader._parse_ref("@py_jobs") == ("ref", "py_jobs")
    assert reader._parse_ref("-1001234567890") == ("ref", "-1001234567890")


def test_peer_survives_restart():
    """The crash this guards: a bare id needs an access_hash Telethon no longer has."""
    from telethon.tl import types

    db.add_source(-1004339003378, "Канал с хэшем", "hashed", "poll", access_hash=8899)
    db.add_source(-4339003379, "Обычная группа", None, "poll")
    db.add_source(-1004339003380, "Старая строка", "legacy", "poll")

    by_id = {s["tg_id"]: s for s in db.list_sources()}

    peer = reader._peer(by_id[-1004339003378])
    assert isinstance(peer, types.InputPeerChannel)
    assert (peer.channel_id, peer.access_hash) == (4339003378, 8899)

    # Basic groups have no access_hash at all, so a missing one is not a defect.
    assert reader._peer(by_id[-4339003379]) == types.InputPeerChat(4339003379)

    # Written before the column existed: fall back to the username, not the id.
    assert reader._peer(by_id[-1004339003380]) == "legacy"

    # Re-adding it backfills the hash, and the fallback gives way to a real peer.
    db.set_access_hash(-1004339003380, 4242)
    repaired = reader._peer({s["tg_id"]: s for s in db.list_sources()}[-1004339003380])
    assert (repaired.channel_id, repaired.access_hash) == (4339003380, 4242)


def test_drop_needs_no_network():
    """A dead chat can no longer be resolved — that is exactly when /remove matters."""
    db.add_source(-1007777777777, "Приватный клуб", None, "live")
    db.add_source(-1008888888888, "Работа для Python", "py_jobs", "poll")

    for ref in ("-1008888888888", "@py_jobs", "https://t.me/py_jobs", "PY_JOBS"):
        assert reader._find_local(ref)["tg_id"] == -1008888888888, ref
    assert reader._find_local("@nope") is None

    # reader.client is None here, so any network call would raise instead of pass.
    assert asyncio.run(reader.drop("-1007777777777")) == "Удалён «Приватный клуб»."
    assert reader._find_local("-1007777777777") is None


def test_tier_needs_a_quote_from_the_text():
    """A card only reaches the clean feed if the model can cite the task."""
    quoted = {"reject": None, "dev_evidence": "телеграм-бот на python с оплатой через юкассу"}
    assert llm.tier(quoted, REAL) == "a"

    # Nothing buildable to cite: the model either invents a quote or returns none.
    assert llm.tier({"reject": None, "dev_evidence": None}, BLAST) == "b"
    assert llm.tier({"reject": None, "dev_evidence": "разработка бота"}, BLAST) == "b", \
        "a quote that is not in the message must not pass"

    # Whitespace and case differ between the message and the quote all the time.
    assert llm.tier({"reject": None, "dev_evidence": "Телеграм-бот   НА Python"}, REAL) == "a"

    # A stated reason outranks any quote — that is the digest and vacancy case.
    assert llm.tier({"reject": "digest", "dev_evidence": "веб-дизайнер"}, REAL) == "b"
    assert llm.tier({"reject": "nonsense", "dev_evidence": "телеграм-бот на python"}, REAL) == "a", \
        "an unknown reason is not a reason"


def test_junk_is_never_delivered():
    """Self-promo, ads and non-dev roles are counted but never sent anywhere."""
    sent = []
    orig_parse, orig_publish = llm.parse, pipeline._publish

    async def fake_parse(context, candidate):
        return dict(ORDER, tier="b", reject=candidate, is_order=True)

    async def fake_publish(payload, link, tg_id):
        sent.append(payload["reject"])

    llm.parse, pipeline._publish = fake_parse, fake_publish
    try:
        for reason in ("self_promo", "not_dev", "no_task", "vacancy", None):
            item = {"tg_id": -1009, "text": reason, "context": [], "link": "l", "sender": None}
            asyncio.run(pipeline._handle(item))
    finally:
        llm.parse, pipeline._publish = orig_parse, orig_publish

    assert sent == ["vacancy", None], f"only deliverable rejects pass through, got {sent}"


def test_llm_alerts_after_repeated_failures():
    """A dead provider must reach the admins, once, and again only after the
    cooldown — not on every request for six hours."""
    sent = []
    orig_alert, orig_client = bot.alert, llm.client
    llm._fails, llm._alerted_at = 0, None

    async def fake_alert(text):
        sent.append(text)

    class Boom:
        class chat:
            class completions:
                @staticmethod
                async def create(**kw):
                    raise RuntimeError("401 subscription expired")

    bot.alert, llm.client = fake_alert, lambda: Boom
    try:
        async def run():
            for _ in range(6):
                try:
                    await llm._json_call("m", "s", "u")
                except RuntimeError:
                    pass
            assert len(sent) == 1, f"one alert per outage window, got {len(sent)}"
            assert "401 subscription expired" in sent[0]

            # Cooldown elapsed: the outage is still on, so remind them.
            llm._alerted_at -= llm.cfg.llm_alert_every
            try:
                await llm._json_call("m", "s", "u")
            except RuntimeError:
                pass
            assert len(sent) == 2, "a lasting outage is re-reported after the cooldown"

        asyncio.run(run())
        assert llm._fails == 7

        # And recovery closes the loop.
        class Fine:
            class chat:
                class completions:
                    @staticmethod
                    async def create(**kw):
                        return type("R", (), {"choices": [type("C", (), {
                            "message": type("M", (), {"content": '{"ids": []}'})})]})
        llm.client = lambda: Fine
        assert asyncio.run(llm._json_call("m", "s", "u")) == {"ids": []}
        assert llm._fails == 0 and llm._alerted_at is None
        assert len(sent) == 3 and "снова" in sent[2]
    finally:
        bot.alert, llm.client = orig_alert, orig_client
        llm._fails, llm._alerted_at = 0, None


def test_tier_b_stays_out_of_group_feeds():
    db.add_target(-1005555555555, 7, "Команда / Заказы")
    db.add_subscriber(4242)
    assert (-1005555555555, 7) in bot._destinations("a")
    assert (-1005555555555, 7) not in bot._destinations("b"), "doubtful cards never hit a feed"
    assert (4242, 0) in bot._destinations("b"), "but they do reach a private chat"
    db.remove_target(-1005555555555, 7)


def test_render():
    one = bot.render(ORDER, ["https://t.me/chat1/10"])
    assert "1500$" in one and "FastAPI" in one and "Источник" in one
    assert "Найдено в" not in one

    many = bot.render(ORDER, ["https://t.me/a/1", "https://t.me/b/2"])
    assert "Найдено в 2 чатах" in many

    assert len(bot.render(dict(ORDER, description="д" * 9000), [])) <= 4096

    escaped = bot.render(dict(ORDER, role="<b>inject</b>"), [])
    assert "&lt;b&gt;inject" in escaped, "user text must be HTML-escaped"

    doubtful = bot.render(dict(ORDER, tier="b", reject="vacancy"), [])
    assert "Спорное" in doubtful and "вакансия" in doubtful, "tier B must say why"
    assert "Спорное" not in one, "a clean order carries no banner"


def test_destinations_cover_threads_and_dms():
    db.add_target(-1001234567890, 42, "Команда / Заказы")
    db.add_target(-1009876543210, 0, "Группа без тем")
    db.add_subscriber(777)
    dests = bot._destinations()
    assert (-1001234567890, 42) in dests, "topic must be addressed by thread id"
    assert (-1009876543210, 0) in dests, "plain group posts with no thread id"
    assert (777, 0) in dests, "DM subscribers still get a copy"

    db.remove_target(-1001234567890, 42)
    assert (-1001234567890, 42) not in bot._destinations()


def test_stats_accumulate_per_chat():
    db.bump(-1001, "cheap", 20)
    db.bump(-1001, "cheap")
    db.bump(-1001, "smart", 3)
    db.bump(-1002, "cheap", 5)
    db.bump(0, "recap")  # process bookkeeping, must never show up as a chat

    today = db.day()
    data = db.stats_between(today, today)
    assert data[-1001] == {"cheap": 21, "smart": 3}, "counters must add, not overwrite"
    assert data[-1002]["cheap"] == 5
    assert 0 not in data, "tg_id 0 is bookkeeping, not chat traffic"

    db.bump_many("passed", {-1001: 2, -1002: 1})
    assert db.stats_between(today, today)[-1001]["passed"] == 2

    # Yesterday has no rows, so a range that excludes today must come back empty.
    assert db.stats_between(db.day(-1), db.day(-1)) == {}


def test_recap_is_claimed_once():
    assert db.claim_recap("2026-01-01") is True
    assert db.claim_recap("2026-01-01") is False, "a restart must not resend the recap"
    assert db.claim_recap("2026-01-02") is True


def test_render_stats():
    data = {-1001: {"seen": 40, "cheap": 40, "passed": 6, "smart": 6, "orders": 2,
                    "maybe": 3, "dupes": 1, "dropped": 2, "rej:not_dev": 2, "rej:digest": 1},
            -1002: {"seen": 9, "cheap": 9, "passed": 0, "smart": 0, "rej:not_dev": 4}}
    blocks = bot.render_stats("Итоги", data, {-1001: "Фриланс <чат>"}, [ORDER, OTHER])
    text = bot._plain(blocks)

    assert "Фриланс <чат>" in text, "blocks carry plain strings, no markup to escape"
    assert "-1002" in text, "an unknown source falls back to its id"
    assert text.index("Фриланс") < text.index("-1002"), "chats with orders rank first"
    assert "figma 1" in text.lower(), "top stack comes from the period's orders"
    assert "спорных 3" in text and "мимо 2" in text, "the new counters show up in the summary"
    assert "не разработка 6" in text, "reject reasons are summed across sources"

    # The wire format is what Telegram validates, so build it here too.
    from aiogram.types import InputRichMessage
    assert InputRichMessage(blocks=blocks).model_dump(exclude_none=True)["blocks"][0]["size"] == 2

    empty = bot.render_stats("x", {}, {}, [])
    assert len(bot._plain(empty)) < 200, "empty period stays short"


for name, fn in sorted(globals().items()):
    if name.startswith("test_"):
        fn()
        print(f"ok  {name}")
print("\nall checks passed")
