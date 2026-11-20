# R11 — Scale and performance

Scope covered: `delivery/outbox.py` (whole), `core/store.py` (schema, connect,
claims/pending, users/groups, plans' cap, the owner's numbers, orders, dedup
queries, deliveries, outbox, broadcasts, stats, journal, prune), `core/match.py`,
`core/users.py`, `core/pipeline.py`, `core/dedup.py`, `core/llm.py` (`_request`,
`_json_call`, `classify`, `parse`), `delivery/telegram.py` (`_readers`, `_queue`,
`deliver`, `reposted`, `_send_row`, `_post_to`, `make_sender`/`outbox_loop`,
`_sample`, `send_recap`, `/stats`, `/users`, `/user`, `/status` counts),
`delivery/account.py` (`own_numbers`, `/me`, `Gate`), `__main__.py` (task
layout). Docs: pipeline.md "Who gets a post", stats.md, vision.md "Scale and
reliability", decisions.md (M4/M5 outbox, review decisions, Team limits).

Not covered: `sources/*` read paths (their own CPU/IO per poll), billing loop
timing beyond the users scan, real Telegram/LLM latencies (simulated), a real
production database (all sizes below are synthetic; the volume of orders a
day in production is not documented anywhere, so results are given per order
and per user and turned into "where it breaks" with stated assumptions).

## How it was measured

Scratch scripts in `/tmp/claude-0/-home-user-tg-parser/07046903-e027-55b9-ab42-9bbcb2d5205c/scratchpad/r11/`
(`r11boot.py` sets the test environment, an on-disk WAL database in the
scratch dir, and makes every Telegram method raise). Everything runs the
project's own code: `store`, `match`, `telegram._readers/_queue/deliver/_send_row`,
`outbox.Sender`, `pipeline.run`, `llm` with a fake provider, the real
dispatcher for `/me`. Readers are seeded by `seedlib.py`: 82 % set up; of
those 62 % Free, 24 % Plus, 14 % Pro (1–5 profiles); 5 % paused, 4 % stopped,
6 % unreachable, 0.2 % banned; one section and one niche a profile (dev 60 %,
design 28 %, video 12 %; 45 % whole niche, else 1–3 sub-niches), budgets,
salaries, countries, formats and places left out at realistic rates; one Team
group per 250 users with 1–5 profiles. About 70 % of all users get cards.

Machine: the review container (one core used, local disk). Times are
wall-clock of synchronous code, i.e. time the single event loop is blocked.

To rerun (from the repo root, `S=<the scratch dir above>`):
`PYTHONPATH=. uv run python $S/fanout.py 10000 50` · `$S/drain_sim.py 10000 burst 50`
· `$S/drain_sim.py 10000 twenty 1 [allpaid]` · `$S/drain_real.py 40 25` (after
fanout 10000) · `$S/llm_burst.py 500 2 10 [deliver]` · `$S/seed_reports.py`
then `$S/reports.py`, `$S/prof_stats.py`, `$S/ud_index.py` (needs a copy named
`prune.sqlite`, made by `$S/prune.py`) · `$S/me_spam.py 7000 5` ·
`$S/thrash.py 20 0` · `$S/outbox_q.py`.

### Fan-out of one post: matching and queuing (`fanout.py`)

| users (active) | `active_users()` | match | `_queue` | **total, loop blocked** | readers matched (median / max) |
|---|---|---|---|---|---|
| 1 000 (710) | 15 ms | 2 ms | 4 ms | **22 ms** (max 167) | 106 / 213 |
| 3 000 (2 100) | 46 ms | 7 ms | 9 ms | **70 ms** (max 239) | 380 / 635 |
| 10 000 (7 010) | 195 ms | 28 ms | 49 ms | **325 ms** (max 521) | 1 112 / 2 160 |
| 30 000 (21 000) | 815 ms | 89 ms | 74 ms | **1 017 ms** (max 1 428) | 2 762 / 8 665 |

`active_users()` is ~65 % `Settings.from_json` of every profile, every post.
Rows written per post: one outbox row per reader queued (Free past 3 a day
are not queued; each capped one is a transaction of its own in `store.capped`).
`deliver()` of one broad post at 10k: 357 ms.

### The outbox: time to the last card (`drain_sim.py`, real `Sender` + `_send_row`, virtual clock, Telegram round trip 80–300 ms)

| scenario | cards at once (paid, Team) | first / median / p90 / **last** |
|---|---|---|
| 1 post, 20 % of 10k users match (1 891 readers; 1 008 Free held 2 h by plan) | 883 | 0 s / 18 s / 32 s / **36 s** |
| same post, every user on a paid plan (the trial makes every new user one) | 1 891 | 0 s / 38 s / 68 s / **76 s** |
| 1 post, 20 % of 3k users, all paid | 561 | 0 s / 11 s / 20 s / **23 s** |
| burst of 50 posts, 1k users | 3 453 | 0 s / 69 s / 125 s / **142 s** |
| burst of 50 posts, 3k users | 10 196 | 0 s / 3.4 min / 6.1 min / **7.0 min** (20/50 orders' last card > 5 min) |
| burst of 50 posts, 10k users | 32 729 | 0 s / 10.9 min / 19.6 min / **21.8 min** (46/50 orders > 5 min, 28/50 > 15 min) |

Real-time check (`drain_real.py`, 10k users, 40k rows queued): 24.2 cards/s
at `SEND_RATE` 25, 1.8 ms CPU per card, so the sender itself is not CPU-bound;
the ceiling is the rate. Turn-taking works: in the 10k burst the smallest
orders (137–208 cards) finished in 94–192 s while the largest took 21.8 min —
no popular post starves the small ones. Team groups do not back the queue up:
a page holds one row per chat, and the busiest group (24 cards at one per
3 s) finished with everyone else. Sustained capacity at 25/s is ~90 000
messages an hour: ≈1 300 orders/hour at 1k users, ≈450 at 3k, ≈137 at 10k
(≈85 at 10k if everyone is on a paid plan or the trial).

### LLM throughput under a burst (`llm_burst.py`, real `pipeline.run`, fake provider 2–10 s a call, 30 % pass stage 1)

| run | stage-1 calls | stage-2 calls | most in flight | stage 1 through 500 | every verdict | cards queued (median / last) | loop lag p99 / max |
|---|---|---|---|---|---|---|---|
| 500 posts, `deliver` faked | 25 | 151 | 6 | 136 s | 193 s | 103 s / 193 s | 7 ms / 94 ms |
| 500 posts, real `deliver` at 10k users | 25 | 151 | 6 | 144 s | 218 s | 113 s / 218 s | **410 ms / 2 468 ms** |

Stage 1 is strictly serial (one batch of `CLASSIFY_BATCH` 20 in flight:
~3.3 posts/s at 6 s a call), stage 2 is `_parse_slots` 5 (~0.8 posts/s,
~3 000 an hour). In the second run `bot.deliver` blocked the loop for 96 s of
the 218 s (median 602 ms, max 1.9 s per order).

### The owner's reports on a big database (`seed_reports.py`, `reports.py`, `prof_stats.py`)

10k users, 100 000 orders in the last 7 days, 1 000 000 deliveries, 300 000
journal rows (14 days), 2 142 428 `user_days` rows (90 days), 297 720 `stats`
rows; 2.2 GB on disk (journal 1.6 GB, orders 461 MB, user_days 85 MB).

| call | time (loop blocked) |
|---|---|
| `/stats` (1 day) and the daily recap, queries | 1.1 s (5 `user_days` full scans ≈ 0.7 s of it) |
| `/stats 7` / `30` / `90`, whole report | 3.0 s / 4.0 s / 5.6 s (`order_payloads` json of every order: 2.6 s at 100k) |
| `/stats когорты` (`cohorts(8)`) | 130 ms |
| `/users` (`_spread(active_users())` + 2× `user_counts`) | 0.65 s |
| `/users тихие`, `/users топ` | 142 ms, 58 ms |
| `/me` (`own_numbers`) at 1k / 3.5k / 7k / 14k / 35k / 100k orders kept | 148 / 174 / 268 / 499 / 841 / 2 264 ms |
| sample after setup (`orders_since(24 h)` + match) at 1k … 100k orders a week | 106 … 471 ms |
| `/block <name>` (`authors_seen`, json over the whole journal) | 6.0 s |
| hourly `prune_seen`, an hour of rows to drop / nothing to drop | 402 ms / 132 ms |
| `dedup.match` worst case (600 candidates past the prefilter, ratio fails) | 174 ms, under `_publish_lock` |

EXPLAIN QUERY PLAN — full scans that matter:

| query | plan | grows with |
|---|---|---|
| `card_spread`, `all_user_numbers`, `flooded` (`user_id > 0`) | `SEARCH user_days USING PRIMARY KEY (user_id>?)` = every row | all history (never pruned) |
| `user_counts` (2nd query), `quiet_users` subquery | `SCAN d` / `SCAN user_days` | all history |
| `outbox_due` | `SCAN o USING INDEX outbox_batch` + 3 temp B-trees (two window sorts) | the whole queue, due or not |
| `outbox_next` | `SEARCH outbox` over `lost` only | the whole queue |
| `orders_since` (`/me`, sample) | `SCAN orders` (+ `json_extract` per row) | orders kept |
| `orders_by(author)` («Блок» redraw), `authors_seen` | `SCAN orders` / scan of `journal` with `json_extract` | orders / journal |
| `prune_seen` deliveries | `SCAN deliveries` (60 ms at 1M) | deliveries |
| `find_user` by username, `audience`, `plans_ending` | `SCAN users` | users (fine at 10k) |

### The event loop: the longest synchronous calls, and what they hold up

The bot is one process and one asyncio loop (`__main__.until_stopped`:
polling, recap, outbox, billing, pipeline, prune, every source). SQLite is
called inline (`store.py` docstring: "every write is a handful of
microseconds at this volume"). While any of these runs, no card is sent
(25 a second lost per second blocked; the sender does not catch up), no
update from polling is handled (taps and payments answered late), no LLM
answer is read, and Telethon's connection is not served.

| call (who triggers it) | 1k users | 10k users | grows with | becomes a problem |
|---|---|---|---|---|
| fan-out of each order, `deliver` (every order) | 22 ms | 325 ms (max 0.5–1.9 s) | users | ~10k users, in bursts (R11-002) |
| `/me`, «Мои цифры» (any user, unlimited) | 37–145 ms at 2k–7k orders kept | same | orders kept a week | any scale, when repeated (R11-001) |
| `/stats`, the recap (admins, daily) | 86 ms (90 days) | 1.1 s (90 days) → ~3 s (a year, extrapolated) | users × days of history | ~10k users after months (R11-004) |
| `/stats 30` / `90` | 0.39 / 0.43 s (7k orders) | 4.0 / 5.6 s (100k orders) | + orders kept | 10k users (R11-004) |
| `/users` (admins) | 43 ms | 0.65 s | users, history | 10k users |
| `/block <name>` (admins) | 0.32 s at 20k journal rows | 6.0 s at 300k journal rows | posts read × 14 days | a busy feed (R11-005) |
| `outbox_due` (every page, every poke) | <10 ms | 75 ms (41k rows) – 715 ms (400k) | queue length | a long queue (R11-006) |
| `prune_seen` (hourly) | — | 0.13–0.4 s at 1M deliveries | deliveries | not before ~10M |
| sample after setup (each new user) | 13 ms + match (7k orders a week) | 106–471 ms (1k–100k orders a week) | orders a day | fine |

Memory (tracemalloc): `active_users()` at 10k is 15 MB, transient, per post;
`order_payloads` for `/stats 7` at 100k orders peaks at 319 MB and
`orders_since` for one `/me` at 211 MB; at a realistic week (≤ 14k orders)
both stay under ~30 MB. Nothing keeps all users or orders resident between
calls; `Sender.last` keeps one float per chat ever written to (≈1 MB at 10k).

## Findings

### R11-001 [P2] Any user can slow card delivery for everyone by repeating /me (or tapping «Мои цифры»); no per-user limit
- **Where:** `src/tgparser/delivery/account.py:380` (`own_numbers`), reached from `cmd_me` (`account.py:1152`) and the `me` screen (`account.py:570`); no throttle in `Gate` (`account.py:1261`).
- **Category:** performance / reliability (hostile input)
- **What:** Every `/me` draws "what your filters kept from you" by loading every order of the last `KEPT_DAYS` (7) and running the full matching for each, synchronously on the one event loop that also sends the outbox, polls Telegram and runs the pipeline. Its cost grows with the orders kept, not with the user, and nothing limits how often one user may ask.
- **Scenario:** 1 000 users, the outbox draining a post at 24.4 cards/s. With 7 000 orders kept (1 000 a day), one user sending `/me` 2 times a second drops cards to 18.3/s, 5 times to 9.1/s, 8 times to 7.7/s with loop lag p50 109 ms — every card, tap and payment answer waits. With 2 000 orders kept (~300 a day) the same 8/s costs 10 % (22.4/s). A script, or a person tapping the screen's button, is enough; any free user can. The cost per call doubles with the orders kept, so it gets worse as sources are added; at ≥5k orders a week this is a P1.
- **Evidence:** `me_spam.py 7000 {0,2,5,8}`: `/me x0/s … outbox sent 24.4 cards/s`; `/me x2.0/s … each /me 145 ms … 18.3 cards/s`; `/me x5.0/s … 143 ms (median) … 9.1 cards/s … p99 185 ms`; `/me x8.0/s … 119 ms … 7.7 cards/s … loop lag p50 109 ms`; `me_spam.py 2000 8`: `each /me 37 ms … 22.4 cards/s`. `me_scale.py` (100k orders on disk, so the `SCAN orders` floor is included): 148 ms at 1k orders kept, 499 ms at 14k, 2.3 s at 100k; peak 211 MB per call at 100k.
- **Fix:** cache the "kept" counts per user for a few minutes (or count them once per order in a cheap in-memory tally); compute them off the loop (`asyncio.to_thread` with its own connection); and add a small per-user rate limit on heavy commands/screens in `Gate` (e.g. one `/me` per 10 s, answered from cache). Effort: S–M.
- **Confidence:** reproduced

### R11-002 [P2] Each new order's fan-out loads and parses every user on the event loop: ~0.3–0.6 s a post at 10k users, 44 % of the loop in a backlog
- **Where:** `src/tgparser/delivery/telegram.py:1565` (`_readers` → `store.active_users()`, `store.py:1482`, `_profiles` → `users.Settings.from_json` per profile), `telegram.py:1718` (`deliver`, and `reposted` at 1754, which calls `_readers` again); `deliver`'s no-match branch (`telegram.py:1741`) loads all users a second time.
- **Category:** performance
- **What:** For every order (and every repost from a new place) every active user's row and every profile's JSON are read and parsed afresh, then matched, then queued — all synchronous. The cost is linear in users: 22 ms at 1k, 70 ms at 3k, 325 ms (max 521) at 10k, 1.0 s (max 1.4 s) at 30k. While it runs nothing else on the loop moves: outbox sends, polling, taps, LLM answers.
- **Scenario:** 10k users, an LLM outage ends and 500 queued posts go through (151 orders): `deliver` blocks the loop 96 s of 218 s (median 602 ms, max 1.9 s each); loop lag p99 410 ms, max 2.5 s — every tap answered seconds late, the outbox sending at roughly half its rate. In steady state (tens of orders an hour) it is under 1 % of the loop; it matters in bursts and from ~10k users.
- **Evidence:** `fanout.py 10000 50` (table above); `prof_users.py`: `from_json` 118 ms of `active_users` 180 ms for 8 338 profiles; `llm_burst.py 500 2 10 deliver`: `bot.deliver per order (sync, loop blocked): median 602 ms, max 1931 ms, total 95.9s`, `event-loop lag: p50 0.1 ms, p99 410 ms, max 2468 ms`.
- **Fix:** keep the readers (with parsed profiles) in memory and invalidate on the few writes that change them (`save_settings`, `add/drop_profile`, `set_flag`, `set_plan`, group binds/flags, `finish_setup`) — or a version counter in the DB; failing that, cache `Settings.from_json` by profile row text. Count instead of loading in the no-match branch. Effort: M.
- **Confidence:** reproduced

### R11-003 [P2] At a few thousand users a burst of orders takes many minutes to deliver, and nothing ever drops a card that has gone stale in the queue
- **Where:** `src/tgparser/delivery/outbox.py` (rate, `turns`), `telegram.py:93` (`SEND_RATE_DEFAULT` 25), `store.py:2127` (`outbox_due`); no age limit anywhere on a queued card row.
- **Category:** performance / ux
- **What:** The outbox is capped at 25 messages/s (Telegram's ~30/s for a bot). A single post reaches its last paid reader in 36 s at 10k users (76 s if every user is on a paid plan or the trial), within the vision's "a minute after it is posted". A burst does not: 50 posts at once (after an LLM outage, a deploy/restart catching up, a busy morning) put the median at-once card 3.4 min late at 3k users and 10.9 min at 10k, the last 7.0 / 21.8 min. Turn-taking keeps it fair (small orders finish in seconds): every order in the queue gets an equal share of the rate (`turn` is renumbered over what is left at each read). So under sustained overload every order's tail drifts later as the number of orders queued grows, and nothing is ever dropped for age: a queued card has no expiry (only `BACKOFF` caps failed tries at about an hour; a card that never failed can wait until its order is pruned after 7 days).
- **Scenario:** 10k users, ~2.7k on paid plans or the trial, peak of 150 orders/hour (above the ~137/hour the outbox can carry at that size): the queue grows through the peak, and readers get cards for orders posted an hour or more before, which the vision calls stale.
- **Evidence:** `drain_sim.py 10000 burst 50`: `at-once cards: first 0s, median 10.9m, p90 19.6m, last 21.8m … orders whose last at-once card took > 5 min: 46/50; > 15 min: 28`; `drain_sim.py 3000 burst 50`: `median 204s, p90 367s, last 419s`; `drain_real.py`: 24.2 cards/s, 1.8 ms CPU a card (the rate, not the CPU, is the ceiling).
- **Fix:** (1) skip card rows whose order is older than a cut-off at their turn (e.g. 2–6 h past `not_before`, counted `delivery:stale`, shown in `/status`) so an overload sheds the oldest cards instead of delaying the new ones; (2) watch `outbox_depth()['oldest']` in `/status` and alert past N minutes; (3) for growth past a few thousand paid readers, Telegram's paid broadcasts (`allow_paid_broadcast`, up to 1 000 messages/s at 0.1 Star per message over the free limit) are the only way past 30/s for one bot. Effort: S for (1)–(2), M for (3).
- **Confidence:** reproduced (virtual-time simulation of the real sender; Telegram's latency and limits assumed)
- **Decision:** M4 "`SEND_RATE` is 25 a second by default" and "orders take turns" — both sound; the risk is the missing age limit and the absence of a visible alarm, not the rate.

### R11-004 [P2] /stats, the daily recap and /users scan all of `user_days`, which is never pruned and has no index by day
- **Where:** `src/tgparser/core/store.py:1500` (`user_counts`), `1553` (`card_spread`), `1561` (`flooded`), `1570` (`quiet_users`), `1759` (`all_user_numbers`); schema `store.py` `user_days` (PRIMARY KEY (user_id, day, kind) only); `telegram.py:1082` (`product_numbers`), `2107` (`send_recap`), `3483` (`cmd_users`).
- **Category:** performance
- **What:** Every one of these filters by `day BETWEEN` but the only key starts with `user_id`, and `_PEOPLE` (`user_id > 0`) makes SQLite walk the whole primary key. `user_days` gains ~6 rows per user per day with a card (≈25k rows/day at 10k users) and is kept for ever, so even `/stats` for today gets slower every day. Each runs on the loop.
- **Scenario:** 10k users, 90 days: `/stats` (today) and the recap 1.1 s of queries, ~0.7 s of it these scans; `/stats 30` 4.0 s, `/stats 90` 5.6 s (with `order_payloads`); `/users` 0.65 s. Linear in history: a year at 10k users is ≈3 s for `/stats` today. At 1k users it is ~10× less and harmless.
- **Evidence:** `reports.py`, `prof_stats.py` (per-part times above); plan `SEARCH user_days USING PRIMARY KEY (user_id>?)`. With one index, `ud_index.py`: `CREATE INDEX … ON user_days (day, kind, user_id, n)` → `/stats 1 … total 526 -> 43 ms`, `/stats 30 … total 1108 -> 522 ms`, plan `SEARCH user_days USING COVERING INDEX … (day>? AND day<?)`; built over 2.1M rows in 2.1 s.
- **Fix:** add that covering index in `connect()`; consider rolling old days of `user_days` into monthly rows. `order_payloads` for `/stats N` could read only the columns it needs (`json_extract` of the stack) instead of every payload. Effort: S.
- **Confidence:** reproduced

### R11-005 [P3] `/block <name>` scans the whole journal with `json_extract`: 6 s at 300k journal rows
- **Where:** `src/tgparser/core/store.py:2027` (`authors_seen`); also `orders_by` (`store.py:1952`, `SCAN orders` on every «Блок»).
- **Category:** performance
- **What:** The CTE extracts `author_id` and `author` from every journal row's JSON, for every lookup, on the loop. With a 14-day journal of a busy feed this is seconds of a stalled bot per admin `/block`.
- **Scenario:** 300 000 journal rows (≈21k posts a day for 14 days): 6.0 s blocked per `/block somebody`.
- **Evidence:** `reports.py`: `authors_seen(['client']) — /block by name 6004 ms`.
- **Fix:** store `author_key`/`author` as columns of `journal` (indexed), or run the lookup in a thread. Effort: S.
- **Confidence:** reproduced

### R11-006 [P3] The outbox re-reads the whole queue with two window sorts on every page — and on every landed send when the due rows are few chats'
- **Where:** `src/tgparser/core/store.py:2127` (`outbox_due`), `2148` (`outbox_next`); `src/tgparser/delivery/outbox.py:153–162` (the second read when nothing on the page can go).
- **Category:** performance
- **What:** `outbox_due` numbers every row of the queue twice (per batch, then per chat) and sorts, filtering `not_before` without an index, so its cost is the whole queue including Free's rows held for two hours: 75 ms at 41k rows (28k due), 156 ms at 100k, 330 ms at 200k, 715 ms at 400k. It runs once per page (every ~8 s at 25/s), on every `poke`, and — when the page holds only chats that were just written to (a few Pro readers owed many cards, Team groups at one per 3 s) — after every send that lands.
- **Scenario:** 40k Free rows waiting, 5–20 readers owed 200 cards each: 5.5 re-reads a second, 11–19 ms each, 6–10 % of the loop; the same at 200k rows would be ~40 %.
- **Evidence:** `outbox_q.py` (table: rows / due / ms), `thrash.py 5 0`, `thrash.py 20 0`: `outbox_due 111 calls = 5.5/s, 19 ms each, 10% of the loop`.
- **Fix:** a partial index `ON outbox (not_before) WHERE lost = 0` for `outbox_next` and the inner filter; read the page from due rows only; skip the immediate second read when the page was read less than a second ago. Effort: S.
- **Confidence:** reproduced

### R11-007 [P3] In a burst, each order's first card waits behind the same lowest-id readers
- **Where:** `src/tgparser/core/store.py:1482` (`active_users` `ORDER BY user_id`) → `telegram._queue` → `store.outbox_add`; `outbox_due` partitions by chat.
- **Category:** performance / ux
- **What:** Every order queues its readers in the same order, so their first rows all land on the same few chats, which take one a second: the k-th order of a burst gets its first card about k seconds late, and the users with the lowest ids always get every card first.
- **Scenario:** 50-post burst at 10k users: the largest orders' first card at 29–58 s.
- **Evidence:** `drain_sim.py 10000 burst 50`: `order 47: 1421 cards, first 58s`.
- **Fix:** shuffle (or rotate by order id) the readers before `outbox_add`. Effort: S.
- **Confidence:** reproduced

### R11-008 [P3] `/status` and `/list` load and parse every user to print a count
- **Where:** `src/tgparser/delivery/telegram.py:2884` (`status_lines`: `len(store.active_users())`), `telegram.py:3437` (`cmd_list`), `store.py:1237` (`group_counts` → `active_groups()`).
- **Category:** performance
- **What:** A count done by building every `User` with parsed profiles: ~200–400 ms of a blocked loop per `/status` at 10k users.
- **Evidence:** `fanout.py 10000`: `active_users` median 195 ms, max 420 ms.
- **Fix:** a `COUNT(*)` with the same WHERE. Effort: S.
- **Confidence:** high

## Checked and found sound
- **Sender CPU and rate:** 1.8 ms CPU per card at 10k users (draw, match again, render, record in one transaction), 24.2 cards/s against `SEND_RATE` 25; per-chat gap held (min 1.6 s in one chat); in-flight capped at 2×rate.
- **Turn-taking and Team groups:** no popular post starves small ones (smallest orders done in 94–192 s inside a 22-min burst); a page of one row per chat keeps groups' 3-s gap from holding DMs; a group's 429 holds only that group.
- **A lone post at 10k users** reaches its last paid reader in 36 s (76 s all-paid) — inside "a minute after" except in bursts (R11-003).
- **`_queue` for Free readers** (owed + `cards_on` + a `capped` transaction each): 4–57 ms a post at 10k, indexed (`outbox_chat`, `user_days` PK).
- **LLM under a 500-post burst:** every verdict in 193 s at 2–10 s a call; at most 6 calls in flight (1 stage-1 batch + 5 stage-2); stage 2 caps at ~3 000 posts/hour, far above any documented intake. Stage 1 being strictly serial (one batch in flight) caps intake at ~2–3 posts/s with a slow model; fine for the feeds read today.
- **Hourly `prune_seen`** at 1M deliveries: 402 ms with an hour to drop, 132 ms with none; journal sweep uses `journal_updated`.
- **Dedup:** `order_by_hash` and `recent_orders` indexed (15 ms over 14k orders in a day); worst-case fuzzy scan 174 ms, bounded by `DEDUP_SCAN`.
- **Per-card lookups** (`reader`, `delivered`, `owed`, `reach`, `marked`, `taken`) all use keys: 0.03 ms for `store.reader`.
- **Memory:** nothing holds all users or orders between calls; transient peaks are 15 MB per fan-out at 10k users and <30 MB for `/me`/`/stats 7` at a realistic week (211–319 MB only at an unrealistic 100k orders a week).
- **Writes:** one transaction per card (WAL, `synchronous=NORMAL`) is cheap at 25/s; `broadcast_send` and `invite_queue` insert in one transaction.

## Questions for the owner
- How many orders and vacancies a day does the feed produce today, and at the peak hour? Delivery capacity at 25/s is ~137 orders/hour at 10k users (~450 at 3k); past that the queue grows (R11-003).
- How late may a card be before it is better not sent at all (R11-003's cut-off)?
- Is Telegram's paid broadcast (Stars per message over 30/s) acceptable as the path past a few thousand paying readers?
- How much RAM/CPU does the VPS have? The bot is one process, one core, one event loop; every number above is time that loop is blocked.

## Noticed outside my scope
- Answers to commands and taps do not go through the outbox and share Telegram's ~30/s with it; at 10k users interactive bursts can exceed the 5/s left, and a 429 on a DM send holds every DM in the outbox (`outbox.py` `hold`) — R04.
- A stale «Готово» tap reaches `screen == "done"` again and reruns `after_setup` → `_sample`, queueing the sample's head message again (`account.py:1058`) — R04/R09, to confirm.
- The journal dominates the database size (300k synthetic rows = 1.6 GB of a 2.2 GB file); growth and backup size of a 14-day journal at a busy feed — R03/R08.
- `dedup.match` scans only the newest `DEDUP_SCAN` (600) orders: at more than ~600 orders a day a repost older than that slips past the fuzzy pass — R05.
