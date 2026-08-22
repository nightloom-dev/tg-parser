"""Self-check: dedup, rendering, claim atomicity, thread fan-out.

    uv run python test_pipeline.py
"""

import os

os.environ.update(
    TG_API_ID="1", TG_API_HASH="x", TG_SESSION="",
    BOT_TOKEN="123456:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw",
    ADMIN_IDS="7", LLM_API_KEY="x", DB_PATH=":memory:",
)

from src.tgparser import bot, db, pipeline  # noqa: E402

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
