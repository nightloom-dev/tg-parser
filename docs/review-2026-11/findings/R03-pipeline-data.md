# R03 — Pipeline and data integrity

Scope covered: read whole — `core/pipeline.py`, `core/dedup.py`, `core/notify.py`, `core/registry.py`, `__main__.py`, `delivery/outbox.py`; `core/store.py` whole for the schema, migrations, claims, queue, retention, orders, outbox, broadcasts' persistence, stats and journal (the users/billing/groups functions only for transactions and migration, their logic is R01/R04); the persistence half of `delivery/telegram.py` (`_readers`, `_queue`, `deliver`, `reposted`, `_send_row`, `_lost`, `_settled`, `outbox_loop`); every platform `store.py` for schema and retention; `docs/pipeline.md`, `docs/operations.md#the-journal`, decisions.md on dedup/outbox/stop. Proved with scratch scripts: kill -9 at five steps and a restart, outbox under failing writes, two processes on one DB, dedup on same-kind orders, schema upgrade from eight past deploys, a year of never-pruned tables, the SQLite variable limit. Not covered: the billing/Team transactions themselves (R01/R04), `llm.py` beyond what stage 2 returns into the pipeline (R05), the sources' cursors (R06/R07), real production volumes (no access: growth figures are synthetic).

Scratch scripts: `/tmp/claude-0/-home-user-tg-parser/07046903-e027-55b9-ab42-9bbcb2d5205c/scratchpad/r03/`
(run as `cd /home/user/tg-parser && PYTHONPATH=. uv run python <scratch>/<name>.py`).

## Findings

### R03-001 [P1] A card whose write-down fails after Telegram took it is sent again — every second, without end, while the database refuses writes
- **Where:** `src/tgparser/delivery/telegram.py:1893-1900` (`_send_row`: `_post_to` then `store.record_delivery`), `src/tgparser/delivery/outbox.py:210-249` (`Sender._one`)
- **Category:** reliability
- **What:** `_send_row` sends the card and only then writes `deliveries` and deletes the outbox row (`record_delivery`). If that write raises, `_one` treats it as a failed *send*: the generic `except Exception` schedules a retry (`outbox_retry`) and the card goes out again. If the retry's own write also fails (the database refuses every write: disk full, `SQLITE_IOERR`, a lock held past `busy_timeout`), the exception escapes `_one`, the row is left exactly as it was (`tries` 0, due now), and the next page read sends it again as soon as `PER_CHAT` (1 s) allows — to every reader of every queued card, at the full `SEND_RATE`, until writes succeed again. Even when only `record_delivery` fails once, the reader gets a second copy 5 s later.
- **Scenario:** the VPS disk fills (logs, a WAL held open by a long read, a backup copy). Reads still work, so every queued card is drawn and sent; nothing can be written down. 500 readers × each queued card × one copy a second — the bot spams every user and risks Telegram's spam limits on the bot account. Same, at a lower rate, with an admin's `sqlite3 tgparser.db` left in a write transaction.
- **Evidence:** reproduced.
  - `r03/outbox_resend.py` — on-disk DB, a second connection takes the write lock right after Telegram accepted the first send (busy_timeout shortened to 0.3 s to run fast): `messages Telegram took for one card to one user: 8` in 4 s; `unretrieved task errors: 7 {'database is locked'}`.
  - `r03/outbox_full.py` — every outbox write raises `database or disk is full` for one fake minute: `one card, 10 readers ...: 601 messages; per reader min 60 max 61`.
- **Fix:** separate "Telegram took it" from "it was written down". In `_send_row`, wrap the post-send bookkeeping: on a DB error after a successful send, keep the message id in memory (e.g. `Sender.sent_unrecorded[row_id] = message_id`), never re-send a row in that set, and retry only the write; or write a "sending" mark (`tries`/`not_before` far in the future) *before* the send in its own transaction, so a failure after it can never make the row due again — a lost write then means at most "not counted", never "sent again". Also stop the sender (and alert) after N consecutive write failures instead of looping. Broadcast rows (`outbox_done` after `_post_to`) have the same hole. Effort: M.
- **Confidence:** reproduced (the mechanism); the trigger is rare but the blast radius is every user.
- **Decision:** decisions.md:345 and :488 accept *one* extra copy for a process killed between Telegram's answer and the write. This is a different window — the process alive and the write failing — and it repeats without bound.
- **Related:** the pipeline has the same shape on a smaller scale: with writes failing, `run()` catches the error from `store.screened` and reads the same batch again after 2 s (plus `CLASSIFY_WAIT` unless the batch is full), calling the stage-1 model each time, with no count and no alert (only a log line), for as long as it lasts.
- **Related:** every write that waits on a lock held by another process blocks the whole event loop for up to the default `busy_timeout` (Python's `timeout=5.0`, `store.connect` sets none): in the scenario above each send costs two 5-second stalls of polling, sources and the pipeline.

### R03-002 [P1] The fuzzy dedup folds distinct orders and vacancies from different clients into one card: the second never reaches anyone
- **Where:** `src/tgparser/core/dedup.py:24-34` (`normalize`), `:79-119` (`match`); `src/tgparser/core/pipeline.py:342-347` (`_publish`)
- **Category:** correctness
- **What:** the fuzzy pass compares stage 2's *retelling* (title + stack + description, cut at 400 chars) — not the post — at 0.72 for two different clients. Stage 2 writes that retelling in a fixed shape ("2-3 sentences: what to do and what to hand over", in Russian whatever the post's language), and the fields that tell two orders apart are not in it: the budget, the client, the company of a vacancy, the contact. Two different clients asking for the same kind of work the same day therefore read as one repost; the later one is folded (`dupes`), its link appended to a card that already went out and is never edited, and nobody is sent it.
- **Scenario:** within `DEDUP_WINDOW` (24 h): @kate wants a logo for a coffee shop, @ivan a logo for a bakery; Acme and Initech both hire a "Senior Python Developer"; two clients want a Tilda landing page. Each second order is folded into the first.
- **Evidence:** reproduced, `r03/dedup_fp.py` and `r03/dedup_fp2.py` (distinct clients, retellings in stage 2's shape, `dedup.match` against the real store):
  ```
  FOLDED (2, 'fuzzy', 0.896) | Логотип для пекарни        (first: Логотип для кофейни, @kate vs @ivan)
  FOLDED (5, 'fuzzy', 0.822) | Дизайн карточек для Ozon    (first: ... для Wildberries)
  FOLDED (4, 'fuzzy', 0.872) | Frontend-разработчик React  (company Альфа vs Бета)
  FOLDED (7, 'fuzzy', 0.789) | Senior Python Developer     (Acme Inc vs Initech)
  FOLDED (6, 'fuzzy', 0.885) | Логотип и фирменный стиль   (кофейня vs стоматология)
  FOLDED (5, 'fuzzy', 0.807) | UI/UX дизайн мобильного приложения (food delivery vs fitness tracker)
  kept   overlap=0.50 | Лендинг на Tilda для фитнес-клуба (differently worded retelling)
  ```
  9 of 9 template-shaped pairs and 4 of 7 freely reworded pairs folded. `tests/test_dedup.py` checks that an *unrelated* order is kept, never a same-kind order from another client.
- **Fix:** fuzzy-fold only when there is positive evidence of the same lead: the same client key (`orders.client`), or the same contact/URL in the post, or the same company for a vacancy; between different known clients require a much higher bar on the *post's own text* (`orders.text`, already stored) rather than the retelling, or don't fold at all. Never fuzzy-fold two vacancies whose `company` differs. Keep the hash pass. Add a check with same-kind orders from different clients. Effort: S–M.
- **Confidence:** reproduced (on retellings I wrote in the prompt's shape; confirm on production with `SELECT ... FROM journal WHERE outcome='dup' AND json_extract(dup,'$.how')='fuzzy'` and compare the two posts' texts).
- **Decision:** M1 (`decisions.md:111`) only fixes which tiers fold into which; nothing chose cross-client folding.
- **Also:** the hash pass (`_collapse`, `store.order_by_hash`) ignores the author too. A Telegram chat message whose contact *is* its author ("Ищу монтажёра на рилс, пишите в лс") posted by two different people hashes the same, and the second is folded before stage 2. Require the same `author_key` (or client) when both posts carry one.

### R03-003 [P2] A post the queue gives up on after a week is neither counted in /stats nor alerted; one that keeps failing after stage 2 re-bills stage 2 every 10 minutes all week
- **Where:** `src/tgparser/core/store.py:751-768` (`prune_seen`: `gave up on ...`), `src/tgparser/core/pipeline.py:517-522` (`_process`: `_setback(pending_id, post, None, ...)`), `:581-589` (`_resume`: order gone), `:624-635`/`:668-675` (`_unreadable`)
- **Category:** reliability
- **What:** the rule in CLAUDE.md is "a loss that cannot be avoided is counted in /stats and alerted with what was lost". The week-old give-up writes a `log.error` and a `gave_up` journal row only: no `stats` counter (it is not in `telegram.LOST`, so "⚠️ Возможно потеряны" never shows it), no `notify.alert` (ERROR lines are not forwarded anywhere — `logs.py` has only stdout and the ring buffer). Same for `_resume`'s "order gone" and `_unreadable`. And a failure *after* stage 2 is set back with `model=None`, which never counts a strike: the post is retried every `LLM_RETRY_MAX` (600 s) for the whole week, never reaches `unparsed`, and — when the failure comes before `insert_order` wrote `pending.order_id` (dedup, a fold's `notify.reposted`) — each retry calls stage 2 again: ~1 000 paid calls for one post.
- **Scenario:** a bug in `telegram.reposted`/`_queue` for one payload shape (or a DB fault around `insert_order`): the post loops for 7 days with a traceback every 10 minutes, then disappears; /stats and the admins never hear of it.
- **Evidence:** code read: `prune_seen` lines 755-768 (no `bump`, no alert); `_setback`'s `strike = model is not None and ...` (line 544); `telegram.py:1005` `LOST = ("unparsed", "failed", "undelivered")`.
- **Fix:** count `gave_up`/`unreadable` per source in `stats` and add them to `LOST`; alert once per sweep with the posts' links (`journal.post` has them). Count a failure after stage 2 as a strike of its own (or cap its tries) so it ends in a counted, alerted state within hours, and keep stage 2's answer (the journal has it) so a retry does not re-bill the model. Effort: S.
- **Confidence:** high

### R03-004 [P2] A post bumped every day reaches every user every day: the repost window is exactly 24 hours, also for the free exact-hash check
- **Where:** `src/tgparser/core/config.py:205` (`DEDUP_WINDOW` 86400), `src/tgparser/core/store.py:1825-1837` (`order_by_hash`), `dedup.match`
- **Category:** ux
- **What:** both the exact hash and the fuzzy pass forget an order 24 h after it was stored. Freelance chats are bumped daily ("актуально", reposted each morning); a repost at 09:05 of an order first read at 09:00 the day before is past the window, becomes a new order, and every matching user gets the same card again — daily, for as long as the client bumps it.
- **Scenario:** a client reposts "Нужен лендинг на Tilda ..." every morning for a week: 7 identical cards per user.
- **Evidence:** `order_by_hash(... created_at > now - window ...)`; `tests/test_dedup.py:67` asserts the opposite on purpose ("past the window it is fair game again").
- **Fix:** give the hash pass its own, longer window — orders are kept `CLAIM_KEEP` (7 days) anyway and the lookup is one indexed probe — e.g. `DEDUP_HASH_WINDOW=7d`, keep the fuzzy scan at a day. A standing monthly offer still comes back after a week. Effort: S.
- **Confidence:** high
- **Decision:** pipeline.md "Reposts and duplicates" chose a day (up from 30 minutes) and the test calls a later repost fair game; this was decided for the team's own feed, before strangers judged the product by repeated cards.

### R03-009 [P2] Nothing stops a second bot process on the same database: both send the outbox and both run the queue
- **Where:** `src/tgparser/__main__.py:99-135` (`main`), `src/tgparser/core/store.py:495-506` (`connect`); the in-process guards `pipeline._publish_lock`, `pipeline._running`, `outbox.Sender.flying`
- **Category:** reliability
- **What:** every "sent once" and "read once" guarantee rests on state held in one process's memory: the rows in the air, the posts being parsed, the publish lock that serialises dedup with `insert_order`. A second process on the same `tgparser.db` (an operator's `uv run python -m tgparser` in the checkout while the unit runs, a second unit with the same `WorkingDirectory` via `SERVICE=`) reads the same outbox page and the same `pending` rows: users get cards twice, stage 1 and 2 are billed twice, and two processes can each store an order for one post (the hash check and the insert are atomic only within one process). Telegram's getUpdates conflict does not stop either process's outbox or pipeline.
- **Evidence:** reproduced, `r03/two_procs.py` (two processes started a second apart on one on-disk DB, 3 orders × 20 readers owed, 50 ms fake Telegram): `cards owed: 60; messages sent: 63` (25 by A, 38 by B). With real latency and a longer overlap the share grows.
- **Fix:** take an exclusive lock at startup — `fcntl.flock(open(DB_PATH + ".lock", "w"), LOCK_EX | LOCK_NB)` before `store.connect()`, exit with a clear message if it is held. Effort: S.
- **Confidence:** reproduced (the trigger is an operator mistake).

### R03-005 [P3] More than 32 766 posts due past stage 1 stop the dispatcher for good
- **Where:** `src/tgparser/core/store.py:635-650` (`due_past_stage_1` → `_posts` builds `IN (?,?,…)` over every due id), `pipeline._dispatcher`
- **Category:** reliability
- **What:** the bundled SQLite takes at most 32 766 variables. With more rows due at once past stage 1 (a long stage-2 outage while stage 1 keeps passing posts), `_dispatch` raises on every wake, the dispatcher logs "dispatch failed" every 2 s, and nothing past stage 1 is processed again — a restart does not help; only the week's give-up shrinks the queue.
- **Evidence:** reproduced, `r03/dispatch_limit.py`: `due_past_stage_1 with 32767 due rows: OperationalError too many SQL variables`.
- **Fix:** `ORDER BY id LIMIT 500` in `due_past_stage_1` (the dispatcher is woken again as tasks finish), or `json_each` as `_profiles` does. Effort: S.
- **Confidence:** reproduced (the trigger needs tens of thousands of posts queued: rare at today's volume).

### R03-006 [P3] `user_days` is read by day range with no index on `day`: every /stats, /users and recap query over it scans the whole, never-pruned table on the event loop
- **Where:** `src/tgparser/core/store.py:211-219` (`user_days`, PK `(user_id, day, kind)`); queries at `:1233` (`group_counts`), `:1525` (`user_counts`), `:1557` (`card_spread`), `:1565` (`flooded`), `:1580` (`quiet_users`), `:1763` (`all_user_numbers`)
- **Category:** performance
- **What:** the table grows ~10 rows per active user per day and is never pruned (by design: /me and the owner's view read history). Queries that filter `day BETWEEN ? AND ?` across users can only use the PK's `user_id > 0` and read every row; they run synchronously on the event loop.
- **Evidence:** reproduced, `r03/growth.py` (1 000 users × 365 days × 10 kinds = 3.65 M rows, 267 MB): `all_user_numbers(7d) 262 ms`, `user_counts 239 ms`, `card_spread 221 ms`, `flooded 215 ms`, `quiet_users 221 ms`; plan `SEARCH user_days USING PRIMARY KEY (user_id>?)` + temp B-tree. One /stats page runs several of these: about a second of the bot, the pipeline and the outbox standing still, growing linearly. (`stats`, 1.17 M rows, is fine: 11–57 ms, its PK starts with `day`.)
- **Fix:** `CREATE INDEX IF NOT EXISTS user_days_day ON user_days (day, kind)` in `connect()` after the ALTERs. Effort: S. (Overlaps R11's /stats-at-scale work.)
- **Confidence:** reproduced

### R03-007 [P3] Nothing checks that a new column reaches an existing database: the self-check only ever builds a fresh one
- **Where:** `src/tgparser/core/store.py:507-530` (the ALTER list), `src/tgparser/sources/*/store.py` (`install()` = `CREATE TABLE IF NOT EXISTS` only; only `telegram/store.py` has an ALTER)
- **Category:** tests
- **What:** a column added to `SCHEMA` reaches production only if someone also adds it to the hand-kept ALTER list; platform stores have no such list at all. The deploy gate runs on `:memory:`, so a forgotten ALTER passes CI and fails in production at the first query that names the column (a runtime `no such column`, not a startup error). It already happened once without consequence: `board_state` grew five columns in 806d5a6 with no ALTER — harmless only because 5bfd771's shape never reached `main` alone (both arrived in merge 538cfca).
- **Evidence:** reproduced the current state as sound (see "Checked and found sound": every `main` deploy since 2026-11-01 opens and keeps its rows); `tests/test_store.py:184` covers only the pre-users "team feed" schema.
- **Fix:** a check that builds each table from the oldest supported schema (or from the `SCHEMA` of the last deployed tag) and asserts that after `connect()` + every `install()` its columns equal a fresh database's; give `apply_schema` an optional `(table, column, decl)` list like core's. Effort: S.
- **Confidence:** high

### R03-008 [P3] A kill between a step's write and its bookkeeping leaves the journal and counters short
- **Where:** `src/tgparser/core/pipeline.py:706-726` (`_screen`: `store.screened` commits, then the journal rows and `cheap`/`passed` counters one by one), `:349-353` (`insert_order` commits, then `bump(TIER_COUNTERS…)` separately)
- **Category:** reliability
- **What:** the post itself is safe at every step (proved below), but a kill right after `store.screened` leaves the batch's journal rows at `queued` and `cheap`/`passed` uncounted; a post stage 1 dropped then has no pending row and a `queued` journal row until the sweep — the journal's own invariant ("ends in one of … or is still in pending") is broken for it. A kill right after `insert_order` loses the `orders`/`vacancies` count (the resume path does not bump it).
- **Evidence:** reproduced, `r03/crash.py run after_screen` then `restart`: `stats: {'orders': 1, 'seen': 1, 'smart': 1}` — no `cheap`, no `passed` for a post that went through both.
- **Fix:** write the counters (and, if cheap enough, the journal outcome) in the same transaction as `screened` / `insert_order`. Effort: S.
- **Confidence:** reproduced

## Checked and found sound

- **Crash points, proved with kill -9 (`os._exit(9)`) on an on-disk DB and a restart** (`r03/crash.py`, two set-up readers, fake model, fake Telegram):
  | Killed right after | Restart did | Cards per reader | Model calls |
  |---|---|---|---|
  | stage 2 answered (`bump smart`) | read it again from stage 2 | 1 / 1 | stage 2 ×2 (`smart` counted 2) |
  | `store.screened` | went on at stage 2 | 1 / 1 | as normal (counters short: R03-008) |
  | `insert_order` (before `deliver`) | `_resume` → card queued | 1 / 1 | stage 2 ×1 |
  | `outbox_add` (before `store.done`) | `_resume`, `outbox_add` ignored the owed rows | 1 / 1 | stage 2 ×1 |
  | Telegram took the card (before `record_delivery`) | sent it again | **2** / 1 | — |
  The last row is the one window decisions.md:345/:488 accepts (at most the messages in the air, ≤ `2 × SEND_RATE`); a SIGTERM lands them first (`until_stopped`, `Sender._land`, `STOP_GRACE`).
- **"No post lost silently" — every path from `sink` traced:** `admit` claims and queues in one transaction; a blocked author is claimed, counted and journalled; stage 1's misses leave with a verdict in the same transaction as the hits move on; a stalled batch is set aside, never dropped; an unparseable stage-1 answer passes the batch through; stage 2 with no verdict raises `NoVerdict` and is set back with backoff and strikes; rejections and non-orders are counted and journalled; an order is written with `pending.order_id` in one transaction, so a restart finishes its card instead of re-folding it; `pending` is deleted only in `_process`'s `else` (no exception), in `screened`, for an unreadable row, and by the week-old sweep. The only uncounted exits are the ones in R03-003.
- **Batches:** one bad post cannot take its batch down — stage 1 strikes are per post and a post that keeps failing alone is passed through on its own (`_setback`, stage 0); stage 2 is per post; `llm.classify` always returns a mask of the batch's length (it passes the batch through on any non-`Stalled` error). `_screen`'s non-`Stalled` failures are DB writes only, and leave the batch at stage 0.
- **Duplicates through the outbox:** `outbox_card` unique index on `(order_id, chat_id)` plus `NOT EXISTS deliveries` in `outbox_add` — a resumed card, a repost's re-queue (`telegram.reposted`), the first-cards sample and a regular card all collapse to one row per chat; a `lost` row also blocks a re-queue. The page holds one row per chat and skips rows in the air, so one chat never has two sends in flight. `_send_row` re-checks `delivered` and the reader's settings at send time.
- **Concurrent copies of one post:** two copies in one batch both reach stage 2, but `_publish` holds `_publish_lock` across `dedup.match` and `insert_order`, so the second is folded by hash (a repost costs one stage-2 read, as documented). A fold is idempotent on a re-read: `append_link` returns None for a link already there, and nothing is counted twice.
- **SQLite usage:** one connection, used only on the event-loop thread — the mail source's `asyncio.to_thread` calls touch IMAP only, never the store, and no other thread or executor uses it; no store function leaves a DML statement uncommitted across an `await` (checked every function with INSERT/UPDATE/DELETE: each commits or runs inside `with _db`; of the four that do not, `join`'s INSERT is committed by the `seen_user` it calls and `_release`, `_owe`, `_tally` are documented as "in the caller's transaction"). WAL + `synchronous=NORMAL`: a kill -9 loses nothing committed (only a power loss can roll back the last commits — at worst one more re-send). `scripts/dump_all.py` opens the DB `mode=ro`; replay/eval use a scratch DB.
- **Schema evolution on a live DB:** for each `main` deploy since 2026-11-01 (88c349a before users, 7bcd443 users, f49b153, 6d4fa56, 538cfca boards, 47ce286 /off, d5cbd86 before billing, 73683dd billing) I built a DB with that version's own `store.connect()` and every platform `install()`, wrote a claim, a queued post, an order, a user, an outbox row, a counter and a journal row with that version's functions, then opened it with the current code (`r03/mig_old.py`, `r03/mig_new.py`): startup succeeded every time, no table lost a row, and `active_users`, `user`, `active_groups`, `outbox_due`, `recent_orders`, `due_past_stage_1`, `insert_order`, `payment_open`, `cohorts`, `user_stats`, `prune_seen`, `lang`, `plans_ending` all ran. The half-finished-rename recovery (`_recover_interrupted`) and the `subscribers` carry-over are idempotent.
- **Growth and retention:** `seen`, `orders` (and with them `deliveries`, `marks`, `takes`, card rows of `outbox`) 7 days; `pending` 7 days with a give-up; `journal` `JOURNAL_DAYS` by last write, never under a queued post; lost non-card outbox rows 7 days; `board_seen` 30 days; `reddit_held` by age; `mail_log` capped. Never pruned on purpose and small: `stats` (fine at 1.17 M rows), `user_days` (see R03-006), `blocked`, `payments`, `broadcasts`, `prompts`, `mail_seen`. Hot-path lookups are indexed (`orders_hash`, `orders_recent`, `outbox_card`, `outbox_chat`, `outbox_batch`, `journal_updated`, PKs of `deliveries`/`seen`/`journal`); `_profiles` uses `json_each`, so the user count has no variable limit.
- **Time:** every stored moment is epoch seconds (`time.time()`); only day keys (`stats.day`, `user_days.day`, the recap claim) are calendar days in `RECAP_TZ` via `ZoneInfo`, and `day_span`/`day_at`/`cards_on` use the same zone, so a plan's daily cap and the numbers agree at midnight. A mark's counts are filed by the day they went to and taken back from those rows. The default zone (Europe/Moscow) has no DST.
- **Supervisor:** a source's crash, its own stray cancellation and a crash during stop are each caught; alerts after 2 straight fails, at most every 30 min; `/off` cancels the reader without the supervisor. A sink that raises for one post crashes only that source, whose cursor has not moved past the post.

## Questions for the owner

- Should two different clients' orders ever be folded by the fuzzy pass (R03-002)? Folding only on the same client/contact loses some cross-posted reposts (a second card) but never an order; the current setting does the opposite.
- How long should a bumped post stay one order (R03-004)? A week for the exact text costs nothing.
- When the database stops taking writes, should the bot stop sending (fail closed) and alert, rather than keep going? (R03-001.)

## Noticed outside my scope

- R08: nothing in `scripts/deploy.sh` or `deploy/` backs up `tgparser.db` or watches free disk space; a full disk is the realistic trigger of R03-001.
- R08: the unit's memory limit / OOM behaviour decides how often the accepted kill-9 window (one re-sent card per message in the air) is hit.
- R11: `store.authors_seen` (`/block` by name) runs `json_extract` over every journal row of `JOURNAL_DAYS` on the event loop; `outbox_due` sorts every due outbox row per page read.
- R06/R07: sources are trusted to stop re-reading posts older than `CLAIM_KEEP` (7 days); HN and the boards check it at startup (`MAX_AGE < CLAIM_KEEP`), anything else that pages back further would replay old posts as new cards to everyone.
