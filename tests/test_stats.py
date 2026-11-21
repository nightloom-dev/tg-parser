"""The numbers: /stats, the recap and the counters behind them.

Run through test_pipeline.py at the repo root.
"""

import asyncio
import re
from datetime import date, timedelta

from src.tgparser.core import llm, store
from src.tgparser.delivery import telegram as bot
from src.tgparser.sources.reddit import adapter as reddit
from tests.helpers import ORDER, OTHER, Msg, args, patched, plain_all


def test_a_day_that_only_drained_the_queue_still_shows_the_models():
    report = plain_all(bot.render_stats("Итоги", {}, {}, [], {}, models={"llm:nim:a": 7}))
    assert "Ни одного сообщения" in report and "Модели: всего 7" in report, report
    assert bot._tokens(999_600) == "1.0M" and bot._tokens(45_000) == "45k"


def test_stats_accumulate_per_source():
    # Counted on a day of its own rather than the clock's: the checks before
    # this one count into today, and a run that crossed midnight in RECAP_TZ
    # on its way here made their today this check's yesterday, which then had
    # rows — a red deploy gate for half a minute a day.
    def pinned(offset: int = 0) -> str:
        return (date(2001, 6, 15) + timedelta(days=offset)).isoformat()

    one, two = "telegram:-1001", "reddit:forhire"
    with patched(store, "day", pinned):
        store.bump(one, "cheap", 20)
        store.bump(one, "cheap")
        store.bump(one, "smart", 3)
        store.bump(two, "cheap", 5)
        # Process bookkeeping, must never show up as a feed.
        store.bump(store.GLOBAL, "recap")

        today = store.day()
        data = store.stats_between(today, today)
        assert data[one] == {"cheap": 21, "smart": 3}, "counters must add, not overwrite"
        assert data[two]["cheap"] == 5, "a second platform counts alongside the first"
        assert store.GLOBAL not in data, "the bookkeeping key is not feed traffic"

        store.bump_many("passed", {one: 2, two: 1})
        assert store.stats_between(today, today)[one]["passed"] == 2

        # Yesterday has no rows, so a range that excludes today must come back empty.
        assert store.stats_between(store.day(-1), store.day(-1)) == {}


def test_recap_is_claimed_once():
    assert store.claim_recap("2026-01-01") is True
    assert store.claim_recap("2026-01-01") is False, "a restart must not resend the recap"
    assert store.claim_recap("2026-01-02") is True


def test_every_reject_reason_reads_in_russian():
    """Each of stage 2's reasons has its words in /stats, and so has every
    reason the counters of older days still hold: `not_dev` from before there
    were three niches, `vacancy` from before vacancies were a section."""
    for reason in llm.REJECT_REASONS:
        assert reason in bot.REJECT_LABELS, reason
    # And the two the code counts on its own: no niche from any model, and a
    # reason that is no word.
    for reason in (llm.NO_NICHE, llm.UNKNOWN_REASON):
        assert reason in bot.REJECT_LABELS, reason
    counters = {"rej:not_niche": 5, "rej:no_pay": 4, "rej:closed": 3, "rej:not_dev": 2,
                "rej:vacancy": 1, "orders": 9}
    assert bot._rejects(counters) == [
        ("не наша ниша: не разработка, дизайн или видео", 5),
        ("без оплаты: бесплатно, за отзыв, тестовое, доля", 4),
        ("уже закрыто: исполнителя нашли", 3),
        ("не разработка (старая причина)", 2),
        ("вакансия в штат (старая причина)", 1),
    ]


def test_render_stats():
    data = {"telegram:-1001": {"seen": 40, "cheap": 40, "passed": 6, "smart": 6, "orders": 2,
                               "maybe": 3, "pitched": 2, "dupes": 1, "dropped": 2,
                               "rej:not_dev": 2, "rej:digest": 1},
            "reddit:forhire": {"seen": 9, "cheap": 9, "passed": 0, "smart": 0,
                               "rej:not_dev": 4}}
    reports = bot.render_stats(
        "Итоги", data, {"telegram:-1001": "Фриланс <чат>"}, [ORDER, OTHER], {}
    )
    text = plain_all(reports)

    assert "Фриланс <чат>" in text, "blocks carry plain strings, no markup to escape"
    assert "reddit:forhire" in text, "a source with no title falls back to its key"
    assert len(reports) == 3, "the totals, then a message per platform"
    assert "figma 1" in text.lower(), "top stack comes from the period's orders"
    assert "спорных 3" in text and "мимо 2" in text, "the new counters show up in the summary"
    assert "отписали 2" in text, "and how many orders somebody wrote to"
    assert "Отписали" in bot._plain(reports[1]), "a column of its own in the platform's table"
    assert "не разработка (старая причина) · 6" in text, \
        "reject reasons are summed across sources, an old reason's counters too"
    overview = bot._plain(reports[0])
    assert "Итого: прочитано 49 · разобрано 6" in overview and "Не в ленте: дублей 1 · мимо 2" \
        in overview, "the funnel in one line, what stayed out of the feeds in the next"
    assert "Возможно потеряны" not in overview, "and the losses only when there are any"
    lost = bot._plain(bot.render_stats("x", {"t:1": {"seen": 3, "unparsed": 1, "failed": 2}},
                                       {}, [], {})[0])
    assert "⚠️ Возможно потеряны: не разобрано 1 · не доставлено 2" in lost, lost

    # The wire format is what Telegram validates, so build it here too.
    from aiogram.types import InputRichMessage
    for blocks in reports:
        assert InputRichMessage(blocks=blocks).model_dump(exclude_none=True)["blocks"][0]["size"] == 2

    empty = bot.render_stats("x", {}, {}, [], {})
    assert len(empty) == 1 and len(bot._plain(empty[0])) < 200, "empty period stays short"


def test_stats_gives_every_platform_its_own_message():
    """One table of 25 rows, shared round-robin between twenty chats and fifty
    subreddits, showed half of neither."""
    data = {f"telegram:{-1000 - i}": {"seen": 90 - i, "orders": 9} for i in range(20)}
    data.update({f"reddit:sub{i}": {"seen": 3} for i in range(reddit.MAX_SUBS)})
    data["mail:n8n"] = {"seen": 2, "orders": 1}

    reports = bot.render_stats("Итоги", data, {}, [], {"reddit": {"poll": 5}}, "стек за 7 дн.")
    first, *platforms = map(bot._plain, reports)
    heads = [text.split("\n")[0] for text in platforms]
    # SOURCES (telegram, here) first, the rest by key: a platform is where it
    # was yesterday, whichever of them had the busier day.
    assert heads == ["Telegram · Итоги", "Почта · Итоги", "Reddit · Итоги"], heads
    assert "telegram:" not in first and "Платформа" in first, "the first one is the totals"
    assert "стек за 7 дн." in first, "a long range admits the stack line is shorter"
    reddit_text = next(t for t in platforms if t.startswith("Reddit"))
    assert all(f"reddit:sub{i} " in reddit_text for i in range(reddit.MAX_SUBS)), \
        "every subreddit gets its row"
    assert "Показаны" not in reddit_text and "опросов · 5" in reddit_text
    assert "Чат" in platforms[0], "Telegram has columns of its own too"


def test_stats_rank_the_feeds_that_were_written_to_first():
    """Orders found is a feed's promise; orders written to is what it gave."""
    data = {"reddit:busy": {"seen": 90, "orders": 6}, "reddit:paid": {"seen": 9, "orders": 1,
                                                                      "pitched": 1}}
    text = bot._plain(bot.render_platform_stats("reddit", "Reddit", data, {}, {}, {}))
    assert text.index("reddit:paid") < text.index("reddit:busy"), text
    assert "Отписали" in text and "отписали 1" in text


def test_stats_for_one_source_shows_what_the_table_has_no_room_for():
    """Five columns describe the Telegram pipeline. cheap, smart, dupes and
    dropped were counted per source and shown only as a grand total."""
    data = {"mail:n8n": {"seen": 9, "passed": 4, "dupes": 2, "dropped": 3, "rej:self_promo": 3}}
    blocks = bot.render_source_stats(
        "«mail» за 7 дн.", data, {"mail:n8n": "n8n · Jobs"},
        {"2026-01-01": {"seen": 9, "orders": 1}, "2026-01-02": {"seen": 0}},
    )
    text = bot._plain(blocks)
    assert "n8n · Jobs" in text and "mail:n8n" in text, "the key too, to feed it back to /stats"
    assert "дублей · 2" in text and "мимо · 3" in text, "counters the wide table has no column for"
    assert "самопиар, портфолио или резюме · 3" in text, "and the reject buckets of this feed alone"
    assert "01.01" in text and "02.01" in text, "day rows say when a feed went quiet"
    assert "ничего не найдено" in bot._plain(bot.render_source_stats("x", {}, {}, {})).lower()


def test_stats_by_day_does_not_let_live_days_cover_for_dead_ones():
    feed = "demo:daily"
    conn = store.conn()
    conn.executemany(
        "INSERT OR REPLACE INTO stats (day, source, kind, n) VALUES (?,?,?,?)",
        [("2026-03-01", feed, "seen", 5), ("2026-03-02", feed, "seen", 0),
         ("2026-03-01", "telegram:-1", "seen", 2)],
    )
    conn.commit()
    try:
        both = store.stats_by_day("2026-03-01", "2026-03-02")
        assert both["2026-03-01"]["seen"] == 7, "days sum across every feed"
        assert both["2026-03-02"]["seen"] == 0, "a dead day is a row, not a missing one"
        one = store.stats_by_day("2026-03-01", "2026-03-02", [feed])
        assert one["2026-03-01"]["seen"] == 5, "and can be narrowed to one feed"
        assert store.stats_by_day("2026-03-01", "2026-03-02", []) == {}, \
            "an empty filter is an empty answer, not invalid SQL"
    finally:
        conn.execute("DELETE FROM stats WHERE day IN ('2026-03-01','2026-03-02')")
        conn.commit()


def test_stats_routes_a_number_a_word_and_a_source_key():
    captured = []

    async def catch_rich(chat_id, thread_id, blocks):
        captured.append(bot._plain(blocks))

    store.bump("demo:routed", "seen", 4)
    store.bump(store.GLOBAL, "llm:nim:routed-model", 3)
    saved = bot._send_rich
    bot._send_rich = catch_rich
    try:
        asyncio.run(bot.cmd_stats(Msg(), args("")))
        assert captured[0].startswith("Пользователи · Статистика за сегодня"), \
            "the users and their cards first"
        assert captured[1].startswith("Статистика за сегодня"), "then the totals"
        assert "routed-model · nim · 3" in captured[1], "and who answered them"
        assert any(c.startswith("demo · Статистика за сегодня") for c in captured), \
            "then each platform"

        asyncio.run(bot.cmd_stats(Msg(), args("7 дни")))
        assert "по дням" in captured[-1] and bot._day(store.day()) in captured[-1]

        asyncio.run(bot.cmd_stats(Msg(), args("demo:routed")))
        assert "demo:routed" in captured[-1] and "прочитано · 4" in captured[-1]

        missing = Msg()
        asyncio.run(bot.cmd_stats(missing, args("нетакого")))
        assert "ничего не нашлось" in missing.replies[0], "a typo gets an answer, not an empty table"
    finally:
        bot._send_rich = saved


def test_platform_counters_stay_out_of_the_feed_reports():
    today = store.day()
    store.bump_platform("demoplat", "poll", 3)
    store.bump("demoplat:feed", "seen", 2)
    feeds = store.stats_between(today, today)
    assert "demoplat" not in feeds, "a platform's own counters are not one more feed"
    assert feeds["demoplat:feed"]["seen"] >= 2
    assert store.platform_stats(today, today)["demoplat"]["poll"] >= 3
    assert store.GLOBAL not in store.platform_stats(today, today), "bookkeeping is not a platform"
    assert "poll" not in store.stats_by_day(today, today).get(today, {})
    try:
        store.bump_platform("demoplat:feed", "poll")
    except ValueError:
        pass
    else:
        raise AssertionError("a feed key is not a platform name")


def test_stats_for_a_platform_has_columns_that_fit_it():
    """The wide table describes the model pipeline. A forum has a step in front
    of it — the letters its headers stopped — and a subreddit's report is worth
    nothing without the polls that did not come back."""
    from aiogram.types import InputRichMessage

    mail_blocks = bot.render_platform_stats(
        "mail", "Почта за 7 дн.",
        {"mail:n8n": {"letters": 14, "seen": 9, "passed": 4, "orders": 3, "maybe": 1,
                      "dupes": 1, "rej:reply": 5, "rej:vacancy": 1}},
        {"cycle": 1400, "cycle_fail": 2, "err:imap": 2, "letters": 17, "foreign": 3},
        {"mail:n8n": "n8n · Jobs"}, {"2026-01-01": {"letters": 14, "seen": 9, "orders": 3}},
    )
    text = bot._plain(mail_blocks)
    for expected in ("Писем", "Новых тем", "Прошло фильтр", "Спорные", "n8n · Jobs",
                     "циклов · 1400", "ошибка: IMAP · 2", "не с форумов · 3",
                     "ответ в уже известной теме · 5",
                     "вакансия в штат", "писем 14", "01.01"):
        assert expected in text, (expected, text)
    assert "🎯" not in text, "the word-list label is gone with the word list"

    reddit_blocks = bot.render_platform_stats(
        "reddit", "Reddit за сегодня",
        {"reddit:forhire": {"seen": 40, "passed": 6, "orders": 2, "maybe": 1}},
        {"poll": 288, "poll_fail": 4, "err:429": 3, "err:antibot": 1, "fetched": 900,
         "fresh": 40}, {"reddit:forhire": "r/forhire"}, {},
    )
    text = bot._plain(reddit_blocks)
    for expected in ("Сабреддит", "Прошло фильтр", "r/forhire", "опросов · 288",
                     "ошибка: 429 · 3", "ошибка: анти-бот · 1", "новых · 40"):
        assert expected in text, (expected, text)
    for blocks in (mail_blocks, reddit_blocks):
        InputRichMessage(blocks=blocks).model_dump(exclude_none=True)

    polls_only = bot._plain(bot.render_platform_stats("reddit", "x", {}, {"poll": 5}, {}, {}))
    assert "опросов · 5" in polls_only, "a platform that read nothing still shows it tried"
    assert "Ни одного" in bot._plain(bot.render_platform_stats("reddit", "x", {}, {}, {}, {}))


def test_stats_routes_a_platform_by_name():
    captured = []

    async def catch_rich(chat_id, thread_id, blocks):
        captured.append(bot._plain(blocks))

    store.bump("reddit:routedsub", "seen", 2)
    store.bump_platform("reddit", "poll")
    saved = bot._send_rich
    bot._send_rich = catch_rich
    try:
        asyncio.run(bot.cmd_stats(Msg(), args("reddit")))
        assert "Reddit за сегодня" in captured[-1] and "Сабреддит" in captured[-1]
        assert "опросов" in captured[-1], "the platform's own counters come with it"

        asyncio.run(bot.cmd_stats(Msg(), args("7 reddit")))
        assert bot._day(store.day()) in captured[-1], "a longer range brings the day rows"

        asyncio.run(bot.cmd_stats(Msg(), args("reddit:")))
        assert "«reddit:»" in captured[-1] and "reddit:routedsub" in captured[-1], \
            "with the colon it is the per-feed view it always was"
    finally:
        bot._send_rich = saved


def test_recap_compares_platforms():
    data = {"telegram:-1001": {"seen": 40, "orders": 2},
            "telegram:-1002": {"seen": 10, "orders": 1},
            "reddit:forhire": {"seen": 9, "orders": 1, "maybe": 2},
            "mail:n8n": {"seen": 5, "orders": 4}}
    text = bot._plain(bot.render_stats("Итоги", data, {}, [], {})[0])
    assert "Платформа" in text and "Почта" in text and "Reddit" in text
    assert text.index("Почта") < text.index("Telegram"), "the platform with more orders leads"
    only = {"telegram:-1001": {"seen": 40, "orders": 2}}
    assert "Платформа" not in bot._plain(bot.render_stats("Итоги", only, {}, [], {})[0]), \
        "one platform is the Итого line already"


def test_the_owners_numbers_read_user_days_by_the_day():
    """`user_days` is never pruned and its key starts with the user, so a
    read of everyone's numbers over some days walked every row ever written
    unless an index begins with the day: /stats for today, the recap and
    /users slowed down every day the bot ran, on the loop that sends the
    cards (R11-004). Each of their reads of it searches by the day, or one
    user's (a group's) days at a time."""
    seen = []
    store._db.set_trace_callback(seen.append)
    try:
        today = store.day()
        bot.product_numbers(store.day(-30), today, {})
        store.top_users(today, today, 5)
    finally:
        store._db.set_trace_callback(None)
    reads = [sql for sql in seen if "FROM user_days" in sql and "BETWEEN" in sql]
    assert len(reads) >= 6, reads
    for sql in reads:
        plan = [row[3] for row in store._db.execute("EXPLAIN QUERY PLAN " + sql)]
        walks = [step for step in plan if re.match(r"(SCAN|SEARCH) (user_days|d)\b", step)
                 and not re.search(r"\((day>\?|user_id=\?)", step)]
        assert not walks, (sql, plan)
