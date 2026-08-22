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

from src.tgparser import bot, db, pipeline, reader  # noqa: E402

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


def test_render():
    one = bot.render(ORDER, ["https://t.me/chat1/10"])
    assert "1500$" in one and "FastAPI" in one and "Источник" in one
    assert "Найдено в" not in one

    many = bot.render(ORDER, ["https://t.me/a/1", "https://t.me/b/2"])
    assert "Найдено в 2 чатах" in many

    assert len(bot.render(dict(ORDER, description="д" * 9000), [])) <= 4096

    escaped = bot.render(dict(ORDER, role="<b>inject</b>"), [])
    assert "&lt;b&gt;inject" in escaped, "user text must be HTML-escaped"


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


for name, fn in sorted(globals().items()):
    if name.startswith("test_"):
        fn()
        print(f"ok  {name}")
print("\nall checks passed")
