# R03 — Pipeline and data integrity

Scope covered: (in progress — being written as I go). Not covered: (in progress).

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

### R03-005 [P3] More than 32 766 posts due past stage 1 stop the dispatcher for good
- **Where:** `src/tgparser/core/store.py:635-650` (`due_past_stage_1` → `_posts` builds `IN (?,?,…)` over every due id), `pipeline._dispatcher`
- **Category:** reliability
- **What:** the bundled SQLite takes at most 32 766 variables. With more rows due at once past stage 1 (a long stage-2 outage while stage 1 keeps passing posts), `_dispatch` raises on every wake, the dispatcher logs "dispatch failed" every 2 s, and nothing past stage 1 is processed again — a restart does not help; only the week's give-up shrinks the queue.
- **Evidence:** reproduced, `r03/dispatch_limit.py`: `due_past_stage_1 with 32767 due rows: OperationalError too many SQL variables`.
- **Fix:** `ORDER BY id LIMIT 500` in `due_past_stage_1` (the dispatcher is woken again as tasks finish), or `json_each` as `_profiles` does. Effort: S.
- **Confidence:** reproduced (the trigger needs tens of thousands of posts queued: rare at today's volume).

## Checked and found sound

## Questions for the owner

## Noticed outside my scope
