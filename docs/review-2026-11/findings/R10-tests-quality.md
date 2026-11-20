# R10 — Tests, code quality, docs drift and tech debt

Scope covered: the whole self-check under `coverage` (statement coverage per
module and per function); every check run in reverse and in two shuffled
orders in one process, and every one of the 422 checks alone in a fresh
process; the full run under a moved clock (time-machine) across midnight in
`RECAP_TZ`, month ends, a year end, a leap day and a far date; an AST scan for
assertions that cannot fail and checks without an assertion; `ruff --select
F,B,ASYNC,PLE,RUF006` over `src scripts tests`, `vulture` over `src`, an AST
scan for project coroutines called without `await`; 40+ doc claims checked
against the code (list under "Checked and found sound"); every setting the code
reads against `.env.example`; `replay.db`; the three `docs/*-plan.md`; the
structure of `telegram.py`, `store.py`, `account.py`, `llm.py`.
Not covered: the content and wording of the docs beyond the claims listed;
branch coverage (statement coverage only); `scripts/` beyond the static checks.

Scratch: `/tmp/claude-0/-home-user-tg-parser/07046903-e027-55b9-ab42-9bbcb2d5205c/scratchpad/r10/`
(`runner.py` runs the checks in any order, `clock.py` under a moved clock,
`bisect.sh` finds the check that breaks another, `cov_report.txt`).

## Findings

### R10-001 [P1] An invoice whose status cannot be read back stays open for ever, and the admins are never told
- **Where:** `src/tgparser/delivery/billing.py:298-303` (`_check_payment`)
- **Category:** correctness (billing; found through the test gap in R10-002)
- **What:** when reading a payment's status fails, `_check_payment` returns early for any row that has an invoice id (`if row["invoice"] or at - row["at"] <= GIVE_UP: return`), so the `GIVE_UP` branch that closes a stale invoice `failed` and alerts the admins is reached only when a status *was* read. An invoice whose read keeps failing is polled every 30 s for ever, logged as a warning each time, never closed and never told — against the module's own promise ("An invoice the provider settles neither way within GIVE_UP … is told to the admins") and billing.md ("an invoice still open after two days — closed `failed`, and the admins told its number").
- **Scenario:** the read-back call fails systematically — the info endpoint checks the signature differently from the create endpoint, the key is rotated in Heleket's cabinet, a `state` other than 0, an HTTP 4xx for that invoice — while the create call works. Users pay; no plan comes; nobody is alerted; `/status` shows nothing; the log gains two lines a minute per open invoice. Since the read path has never run against Heleket (R10-002), this is the failure mode a first live payment is most likely to hit.
- **Evidence:** `scratchpad/r10/unreadable_invoice.py` (real `billing.check`, `_status` raising `ProviderError("… HTTP 401 …")`):
  ```
  day  0: status='open' alerts=0
  day  1: status='open' alerts=0
  day  3: status='open' alerts=0
  day 30: status='open' alerts=0
  ```
- **Fix:** on a read failure past `GIVE_UP`, close `failed` and alert with the last error, invoice id or not (keep "never made" → `expired` for a row with no invoice); and alert once when the reads of all open invoices have failed for N passes in a row (a broken key or endpoint, as `llm._health` does for providers). A check for each. Effort: S.
- **Confidence:** reproduced
- **Note:** the same defect as R01-005 (rated P2 there). Rated P1 here because it is the likely failure of a read path that has never run against the provider (R10-002), and its effect is paid users without access and silent admins.

### R10-002 [P1] The money path's read-back half has never run: the tests fake `_status`, and Heleket was never called live
- **Where:** `src/tgparser/delivery/billing.py:132-137` (`_status`), `:91-111` (`_call` error paths), `:292-306` (`_check_payment`: stub expiry, "never made"); `tests/test_billing.py:81` (`test_the_provider_s_answers_settle_close_or_tell_the_admins`)
- **Category:** tests
- **What:** Settling a payment depends on `_status` turning Heleket's `/payment/info` answer into a `payment_status`, by invoice uuid or, after a restart, by order id. No check runs that code: the settlement check replaces `billing._status` with a fake that answers `"paid_over"` whenever `row["invoice"] is None`, so its assertion "the one found by its order id too" passes without the order-id request ever being built. Coverage confirms `_status` (136-137), `_call`'s non-JSON / non-200 branches (106-110), the stub invoice's expiry after `GIVE_UP` (295-297) and the "never made" close (306) are never executed. `docs/billing.md` says how Heleket's answers are read "is from its public docs and has not been run against it yet".
- **Scenario:** if `/payment/info` answers with the status under another name or deeper in `result`, `_status` reads `""`: every paid invoice stays `open`, is read every 30 s for two days, then closed `failed` with an admin alert — the first paying users pay and get no plan for up to 48 h, each sorted out by hand with `/plan`. If the call itself is refused (a signature the info endpoint checks differently, a `state` other than 0), it is R10-001: open for ever, nobody told.
- **Evidence:** `cov_report.txt`: `billing.py 86%`, missing `106-107, 110, 136-137, ..., 295-297, 306`. The fake: `async def status(row): if row["invoice"] is None: return "paid_over"` (test_billing.py:89-94).
- **Fix:** a contract check that feeds a recorded Heleket `/payment/info` body (paid, paid_over, cancel, wrong_amount, an unknown order id) through the real `_call` → `_status` → `check` with the fake `ClientSession` the signing check already has, asserting the request body (`uuid` vs `order_id`); checks for the stub's expiry and "never made". Before launch: one real invoice of the smallest sum end to end (create, pay, settle, plan extended), and record that answer as the fixture. Effort: S (checks) + S (live run).
- **Confidence:** high (the gap); the defect itself is plausible — a real `/payment/info` answer would confirm or clear it.

### R10-003 [P2] The startup wiring is never executed by the self-check, and the deploy restarts before it is proven
- **Where:** `src/tgparser/__main__.py:22-52` (`_wire`), `:99-121` (`main`)
- **Category:** tests / ops
- **What:** `__main__` is 54% covered: `until_stopped` is tested, `_wire` and `main` never run. Every check wires `notify.deliver`/`alert` by hand. A mistake in `_wire` or `main` (a renamed hook, a new `delivery.*` hook not wired, a loop added with a typo) passes the gate.
- **Scenario:** such a commit is pushed to `main` → `deploy.sh` runs a green self-check → `systemctl restart` stops the working bot → the new process dies at startup → the script's 3-second probe turns the run red, but the old process is already gone and `Restart=always` loops; the feed and billing are down until someone pushes a fix. An unwired hook that does not crash (`delivery.source_reads`, `recent_letters`, `add_source`) is silent: a command stops working.
- **Evidence:** `cov_report.txt`: `__main__.py 54%`, missing `25-52, 100-121`.
- **Fix:** a check that calls `_wire` with two fake sources (one with `letters`, `add`, `drop`) and asserts every hook it is meant to set is set and callable; and one that runs `main()` with `until_stopped` patched to return, so validation, `registry.load`, `connect` and the wiring are executed. For the deploy (R08): a `--check` mode that runs `main()`'s validation, `registry.load`, each source's `validate()` and `_wire` against the real `.env` — not `store.connect()`, whose migrations must not run beside the live process — and starts nothing, called by `deploy.sh` before `systemctl restart`, so a bad `.env` or a startup error never stops the running bot. Effort: S.
- **Confidence:** high

### R10-004 [P2] `replay.db` is a tracked file, and the default output of `scripts/replay.py`: a replay writes real posts into it
- **Where:** `replay.db` (repo root, committed in `7e2efa6`, 2026-09-21), `scripts/replay.py:41`, `.gitignore`
- **Category:** ops / privacy
- **What:** `replay.db` is an empty database of the September schema (`subscribers`, `targets`, `seen(tg_id, msg_id)`, ...). Nothing reads it; it exists because `replay.py` writes into `replay.db` relative to the working directory when `REPLAY_DB` is unset, and it was committed once. `.gitignore` ignores `tgparser.db*` but not `replay.db*`.
- **Scenario:** the owner runs `uv run python scripts/replay.py run samples.jsonl` from the repo root (as README and hn.md/boards.md show) → `store.connect()` migrates the tracked file and the run fills `journal`, `orders` and `seen` with captured messages, authors and handles → `git status` shows `replay.db` modified (and `replay.db-wal`/`-shm` untracked while it runs) → a `git commit -a` puts real users' messages into history, and a push to `main` is a deploy. CLAUDE.md: "Nothing secret in logs or the repo".
- **Evidence:** a copy of `replay.db` opened by `store.connect()` migrates cleanly and changes (sha1 `604bcfd…` → `50b376f…`); `git check-ignore replay.db replay.db-wal` matches nothing.
- **Fix:** `git rm replay.db`; add `replay.db*` (and `*.db-wal`, `*.db-shm`) to `.gitignore`. Effort: S.
- **Confidence:** reproduced

### R10-005 [P2] The Telegram reader's failure paths and `/add`/`/remove` of chats have no check
- **Where:** `src/tgparser/sources/telegram/adapter.py` (62% covered): `_catch_up` 339-350, `_poll_loop` 353-375, `_sweep_loop` 414-430, `_register` 449-465, `_add_by_invite` 467-503, `add` 525-552, `drop` 554-575
- **Category:** tests
- **What:** the reading of a message (`_offer`), the backlog and the disconnect are tested; what Telegram answers when it is unhappy is not: a `FloodWaitError` (handled by sleeping `exc.seconds + 5` inside the round, which holds every polled chat for that long), an unresolvable peer (`ValueError`), an `RPCError`, the poll round's pacing, and the whole of `/add` (username, invite link, join limit `MAX_JOINS_PER_DAY`) and `/remove`. This is the account whose ban is the product's biggest platform risk, and the code that decides its request pattern is the least tested in the repo.
- **Scenario:** a regression in `_catch_up`'s exception handling (a new Telethon error class, a refactor) turns one dead chat into a supervisor restart loop of the whole account, reconnecting every 5 s–5 min — the pattern that gets a userbot flagged — and the gate stays green.
- **Evidence:** `cov_report.txt` lines above; `missing_by_fn.py` output in scratch.
- **Fix:** checks with the fake client `test_telegram_source.py` already has: `iter_messages` raising `FloodWaitError(seconds=…)`, `ValueError`, `RPCError` → the round goes on, the cursor stays, no restart; `/add` of a username, an invite hash, the join limit; `/remove`. Effort: M.
- **Confidence:** high

### R10-006 [P2] Other failure paths with no check: the mailbox alert, HN's HTTP errors, a group's flood wait, the recap clock
- **Where:** `sources/mail/adapter.py:830-861` (`_health`: "Почта не читается" / back up), `_connect`/`_close`/`_ensure` partly; `sources/hn/api.py:200-225` (`_attempt`, retry/give-up), `hn/adapter.py:286-297` (`run`), `:393-396` (`_lost`); `delivery/outbox.py:224-225` (`TelegramRetryAfter` in a group's chat: only that chat is held), `:234-235` ("chat not found" → unreachable); `delivery/telegram.py:2098-2104` (`_sleep_until_recap`), `:2140-2146` (`recap_loop`); `delivery/billing.py:317-327` (`loop`); `core/store.py:720-729` (`prune_loop`); `core/pipeline.py:612-616, 749-753` (the dispatcher's and `run`'s exception handling)
- **Category:** tests
- **What:** each is the path that runs when something outside breaks, which is exactly when nobody is watching. The mailbox's dead-mailbox alert (18 lines) never runs in the suite; nor does a group-only `RetryAfter`, which by design must not hold everyone's cards; nor the recap's next-10:00 computation.
- **Scenario:** e.g. a refactor of `_one` swaps the group branch → one busy Team group's flood wait stops every DM's cards for its duration, and the gate stays green.
- **Evidence:** `cov_report.txt`, grouped per function in scratch.
- **Fix:** one check each, with the fakes `tests/helpers.py` already has (`FakeIMAP`, the outbox's fake clock, a fake `aiohttp` session). Effort: M in all.
- **Confidence:** high

### R10-007 [P3] A full run that crosses midnight in `RECAP_TZ` fails: the deploy gate is red for ~30 s a day
- **Where:** `tests/test_stats.py:39` (`test_stats_accumulate_per_source`)
- **Category:** tests
- **What:** the check asserts yesterday has no stats rows. Checks earlier in the run bump today's counters; when the run starts before 00:00 Moscow and reaches this check after it, "today" has become yesterday and the assertion fails.
- **Scenario:** a push to `main` (or a hand deploy) between ~23:59:30 and 00:00 Moscow → the self-check on the VPS fails → the deploy aborts red (safely: nothing restarted). Re-running fixes it.
- **Evidence:** `clock.py` at 2026-11-30T23:59:40+03:00, 2026-12-31T23:59:40+03:00, 2027-02-28T23:59:40+03:00: `421 ok, 1 failed: ['test_stats_accumulate_per_source']`; at 23:59:40 UTC (02:59 Moscow), on a leap day and at a plain date: 422 ok.
- **Fix:** assert on a day no check writes (`store.day(-400)`), or compute `today` once and compare `stats_between(day_before(today), …)` with what this check wrote. Effort: S.
- **Confidence:** reproduced

### R10-008 [P3] Three checks pass only because of the run's name order, and one does not test what it names
- **Where:** `tests/test_dedup.py:84` (`test_overlap_prefilter_is_what_actually_separates_orders`), `tests/test_cards.py:624` (`test_a_doubtful_card_is_kept_and_counted_and_sent_to_nobody`), `tests/test_mail.py:364` (`test_mail_first_run_does_not_replay_the_inbox`)
- **Category:** tests
- **What:** (a) the overlap check never inserts the order it compares against: `assert dedup.find_duplicate(inflected) is not None` passes on whatever row an earlier check (`test_dedup`) inserted from the shared `ORDER` fixture, and fails when run alone. operations.md documents the dependency, but the assertion would pass on any near-`ORDER` row, not on the prefilter's own verdict for this pair. (b) The doubtful-card check's stage-2 fields are `dict(ORDER, …)`; after `test_same_client_gets_a_lower_bar` (which inserts `ORDER` too) its first post is folded as a repost and the check fails with `KeyError: 'tier'` — it passes only because `test_a…` sorts before `test_s…`, against helpers.py's own rule that fixtures "never are one to dedup … to any other check's orders". (c) Both mail checks use topic `9001`; after `test_mail_journal_reads_the_database_and_nothing_else` the claim ledger drops the first-run check's letter.
- **Scenario:** renaming a check, or adding one that inserts `ORDER`, turns the gate red for a reason unrelated to the change, or (a) keeps it green after the prefilter breaks for this pair.
- **Evidence:** `runner.py reverse`: (b) and (c) fail; `runner.py shuffle:1`: (b); `shuffle:2`: (a) and (b); `runner.py exact test_overlap_prefilter_is_what_actually_separates_orders` alone: `AssertionError: inflection is not a new order`; `bisect.sh` names the culprits above (`test_same_client_gets_a_lower_bar` for (b), `test_mail_journal_reads_the_database_and_nothing_else` for (c)). All 32 modules pass run alone (`test_pipeline.py test_<area>.py`).
- **Fix:** (a) insert `stored` in the check and assert `== oid`; (b) unique fields for its stage-2 answer (`gibberish(...)` as the other checks do); (c) a topic id of its own. Effort: S.
- **Confidence:** reproduced

### R10-009 [P3] Docs drift: what is wrong or missing
- **Where / what:**
  - `README.md` "Layout" has no row for `core/users.py`, `core/match.py`, `core/facts.py`, `core/niches.py`, `delivery/account.py`, `delivery/billing.py`, `delivery/outbox.py`, `delivery/texts.py`, `delivery/texts_en.py`, `scripts/screens.py` — the money module and the outbox among them (`users`, `match`, `account`, `billing`, `outbox` appear only in the docs index).
  - `README.md` "Docs index" omits `docs/product/` (vision, milestones, decisions), which root `CLAUDE.md` and BRIEF send readers to; it is only linked inside "Design history".
  - `src/tgparser/delivery/CLAUDE.md:82`: "their own «Отписал» (`store.marks`)" — there is no `store.marks`; it is `store.mark` / `store.marked` (and the `marks` table).
  - Admin copy in `delivery/telegram.py:2574-2589` (`cmd_add`): "Reddit отвечает не чаще раза в минуту" and "Сабреддиты проверяются раз в ~75с, так что их пачка займёт часы" — stale since Reddit is read from Arctic Shift: a check is one archive request, references go `ADD_GAP` (5 s) apart, and a 422 is retried after 30 s (reddit.md "/add checks…"; the code's own comment at :2503-2507 says so).
  - `pyproject.toml`: aiohttp is "named here because the Reddit source fetches its feed with it directly" — it is used by billing, HN, the boards and Arctic Shift.
  - `docs/stats.md:18` links `pipeline.md#the-strict-gate`; the section is now "The two gates" (`#the-two-gates`). The only broken link or anchor among all relative links in the repo's Markdown, and none of the `docs/…md#…` references in code, `.env.example` or the CLAUDE.md files is broken.
- **Category:** docs
- **Fix:** the lines above. Effort: S.
- **Confidence:** high

### R10-010 [P3] Dead code and lint nits (no real defect found by the static checks)
- **Where:** `core/config.py:160` `llm_base_url`, `:195` `llm_timeout` — never read (`_providers()` reads `LLM_BASE_URL`/`LLM_TIMEOUT` from the environment itself), so a reader of `cfg` sees a value nothing uses; `delivery/telegram.py:3282` loop variable `ref` unused; tests: `test_billing.py:293` f-string without placeholders, `test_team.py:45` unused import `everything`, `test_registry.py:74` restores `registry.RESTART_MIN = 5.0` by literal instead of the saved value; `tests/helpers.py` imports `httpx2`, a transitive dependency of `openai`, not declared.
- **Category:** maintainability
- **What:** ruff (F, B, ASYNC, PLE, RUF006) found no undefined name, no unreachable code, no dangling task, no shadowing that hides a bug; the B023 hits in `test_llm_chain.py` are closures used within their own iteration (correct); the ASYNC110 hits are bounded test polls. Vulture at 80% found only `notify._unwired`'s `**kwargs` (deliberate). No project coroutine is called without `await` (AST scan). Every `create_task` result is kept.
- **Fix:** delete the two attributes; the nits. Effort: S.
- **Confidence:** high

### R10-011 [P3] Tech debt: a split plan for after launch, and the debts that are launch risks
(See the section "Tech debt" below; filed as one finding so it is counted.)

## Tech debt

Sizes: `delivery/telegram.py` 3715 lines (rendering 219-1563, delivery 1563-2096,
recap 2096-2149, commands 2149-3444, the owner's view 3444-3715);
`core/store.py` 2588 (schema and migrations 1-580, then queue, users, groups,
payments, orders, blocks, switches, outbox, broadcasts, stats, journal);
`delivery/account.py` 1314; `core/llm.py` 1257 (prompts 51-227, health and
alarms 284-492, the chain router 492-1027, the stages 1027-1257);
`delivery/texts.py` 1815 and `texts_en.py` 1255 (data, not logic).

**Debts that are launch risks** (do not refactor now; guard them):
1. **No test of the process as it starts** (R10-003) and **no test of the
   provider's answers** (R10-002) — the two places where the gate is green and
   production can still be wrong on day one.
2. **`telegram.py` is where every hot fix of the first weeks will land**:
   cards, the outbox's sender, the recap and 25 commands share one module
   and its module-level state (`_unsent_told`, `_report_retry`, `_naming`,
   hooks assigned by `__main__`). A fix to an admin command re-imports and
   re-risks the card path. Mitigation now: the checks above, and small,
   reviewed commits on a branch.
3. **One shared in-memory database for 422 checks**, order-dependent by design
   (operations.md): every new check can break an unrelated one (R10-008), and a
   filtered run cannot be trusted. Cheap guard now: run the suite in reverse
   order in CI as a second job (a `runner.py`-like option in `test_pipeline.py`),
   so new order dependencies are caught when written.
4. **`store.py`'s section markers mislead**: the "payments" section (1242-1768)
   also holds the user lists, the funnel, cohorts, the invitation, lag and
   command stats — 26 functions that are not payments. Someone looking for the
   payment code finds it mixed with the owner's statistics.

**Split plan, in order, after launch** (each step is a move with no change of
behaviour, its own commit, the gate green before and after; the names are what
the code already calls these parts):
1. `delivery/telegram.py` → `delivery/cards.py` (`render`, `_gist`, `_quote`,
   `_clip`, `_flat`, `_pages`: lines 219-~720, pure functions, plus `_card`
   from 1696 — the easiest and most valuable cut, since it is what the users
   see: lines 219-1563 touch no bot, dispatcher or `ADMINS`, and of the hooks
   only `source_titles`, twice — pass it in);
   `delivery/stats_view.py` (`render_stats` 1056, `product_numbers`,
   `render_product`, `render_source_stats`, `render_platform_stats`,
   `render_days`, `_plain`: ~720-1563, `/stats`, and the recap 2096-2149); `delivery/send.py` (`deliver`, `_queue`, `_readers`,
   `_send_row`, `_post_to`, `_lost`, `_settled`, `outbox_loop`: 1563-2096);
   `delivery/admin.py` (commands 2149-3444 and the owner's view 3444-3715,
   on their own router). What stays in `telegram.py` is the bot, the
   dispatcher, the routers' order and the hooks.
2. `core/store.py` → a `core/store/` package with the connection and
   migrations in `__init__` (so `store.X` call sites keep working through
   re-exports), and `queue.py`, `users.py`, `groups.py`, `payments.py`,
   `outbox.py`, `stats.py`, `journal.py` by the existing section markers —
   moving the 26 statistics functions out of "payments" first.
3. `core/llm.py` → `llm/prompts.py` (the prompt text, which changes most and is
   reviewed by different eyes), `llm/chain.py` (gates, health, `_pick`,
   `_request`, `_json_call`), `llm/stages.py` (`classify`, `parse`, `tier`).
4. `delivery/account.py` → `screens.py` (drawing, 178-671) and `taps.py`
   (671-1065), commands and the Gate staying.
5. Tests: give each module its own database (a fixture that `connect()`s a
   fresh `:memory:` per module) once the order dependencies above are fixed;
   then the order-dependence note in operations.md can go.

## Checked and found sound

- **Coverage overall 92% of statements** (9895, 751 missed). Fully or nearly
  covered: `core/users.py` 100%, `match.py` 98%, `facts.py` 99%, `dedup.py`
  98%, `store.py` 97%, `llm.py` 96%, `outbox.py` 95%, `account.py` 96%,
  `reddit/adapter.py` 95%, `boards` 93-100%, `groups.py` 91%.
- **Schema setup on an old database**: a copy of the committed September
  `replay.db` (`seen(tg_id,msg_id)`, `stats(tg_id)`, `subscribers`, `targets`)
  opens with today's `store.connect()` and has every table after it;
  `tests/test_store.py` holds the team feed's production schema, a migration
  killed half way and the first queue.
- **The ban gate** (`account.Gate`) is an outer middleware on messages and
  taps; `test_a_banned_user_gets_a_short_refusal_and_nothing_else` covers
  commands, free text, `/support`, a group, a settings tap and a card's button,
  and that an admin is never turned away.
- **The supervisor**: crash isolation, backoff, `/off`/`/on` during a run and
  during a backoff, a cancellation from inside the source, alerting — all
  checked; only "stopped on its own" (447-448) is not.
- **The outbox's send/resume**: covered at 95% — rate, per-chat spacing,
  turns, restart resume, in-air rows, retry-after, lost rows; gaps in R10-006.
- **Isolation**: every one of the 32 modules passes run alone
  (`test_pipeline.py test_<area>.py`); every single check run alone in a fresh
  process passes except the overlap check (R10-008) — see the scratch file
  `isolated.txt`. Reverse and shuffled orders: only the three checks in R10-008 fail.
- **Time**: the full run at 23:59:40 UTC on a month end, at 00:30 Moscow
  on a leap day (2028-02-29), just before the recap hour (09:59:40 Moscow), at
  a far date (2027-06-15) and at 2026-01-01 passes; only
  the Moscow-midnight crossing fails (R10-007). Randomness in the checks is
  seeded (`random.Random(7)`, `helpers.gibberish(seed)`). The timing-based
  checks (`test_llm.py:444`, `test_registry.py`) held with four runs in
  parallel on four cores.
- **Assertions**: an AST scan found no constant, tautological or tuple
  assertion and no check without an `assert`/`raise`; the runner refuses async
  checks and duplicate names; `tests/__init__.py` refuses a database other than
  `:memory:`.
- **Static checks**: see R10-010 — no real defect.
- **No network**: the whole self-check passes in a network namespace with no interface (`unshare -rn`), 29 s: no check reaches a real host.
- **Settings**: every setting the code reads (59 names, plus the dynamic
  `<PROVIDER>_BASE_URL/_API_KEY/_TIMEOUT` and `WEB3CAREER_TOKEN`) is in
  `.env.example`; the four in `.env.example` the grep did not see are those
  dynamic reads.
- **Doc claims checked and right** (beyond R10-009): `SEND_RATE` 25 and its
  1-30 check; `outbox.STOP_GRACE` 10 s; `PER_GROUP` 3 s; `BACKOFF` 5 s, 30 s,
  2 min, 10 min, 30 min; the in-air cap `2 × SEND_RATE`; `TimeoutStopSec=30`;
  `ADD_GAP` 5 s; `MIN_BASE` 20; `FLOOD_PER_DAY` 50; `STATS_ROWS` 300 and
  `LIST_ITEMS` 200; `COHORT_WEEKS` 8; `STRUCK_OUT_EVERY` 6 h; `LLM_RETRY_MIN`
  15, `LLM_RETRY_MAX` 600, `LLM_TIMEOUT` 120, `NIM` 40 s,
  `LLM_ALERT_AFTER` 3, `LLM_ALERT_EVERY` 1800, `LLM_FALLBACK_ALERT_AFTER`
  1800; `MAIL_RETRIES` 5, `MAIL_SELF` nightloom, `LI_QUIET` 36 h,
  `MAIL_LI_ROLE_TTL` 30 days; `JOURNAL_DAYS` 14; `DEDUP_RATIO` 0.72,
  `DEDUP_RATIO_CLIENT` 0.6; Reddit `LOOKBACK` 10 min, `PARALLEL` 2,
  `REQUEST_GAP` 0.5 s, `MIN_INTERVAL` 60, `MAX_SUBS` 300,
  `REDDIT_MAX_AGE`/`HN_MAX_AGE`/`BOARDS_MAX_AGE` 259200, intervals 300/300/900;
  `POLL_INTERVAL` 75, `SWEEP_INTERVAL` 180, `MAX_JOINS_PER_DAY` 3; claim
  retention 7 days; Remotive every 6 h; the supervisor's 5 s-5 min; the plans
  table, prices, `TERMS`, the 5-day `plus` trial; billing `POLL` 30 s,
  `LIFETIME` 1 h, `ACCURACY` 1%, `GIVE_UP` 2 days; `PER_MONTH` 160 hours;
  the commands table against `PUBLIC_COMMANDS`/`ADMIN_COMMANDS`;
  `SUPPORT_TEAM`; the setup's seven taps and `ROOM` 16/10; `deploy.sh`
  (frozen sync, gate, unit only if changed, 3-second probe) and both
  workflows; every function name the delivery/core CLAUDE.md files cite
  exists except `store.marks`; `scripts/replay.py` and `eval.py` force a
  scratch database and `DRY_RUN`.
- **The three plan docs are done, not plans**: `hn-orders-plan.md` (`sources/hn/`),
  `linkedin-alerts-plan.md` (`mail/linkedin.py`, on by default; step 8 and one
  question open) and `multi-provider-plan.md` (`config.providers`, chains)
  are implemented; each opens with a "Design history" banner and README files
  them under "Design history", where an area doc wins.

## Questions for the owner

- Has a real Heleket invoice ever been created, paid and read back (R10-002)?
  If not, one at the smallest sum before launch is the cheapest insurance on
  the money path.
- Do you want the suite's order dependence kept (documented) or removed? A
  reverse-order CI job is a cheap middle ground.

## Noticed outside my scope

- R06: `TelegramSource._catch_up` sleeps `FloodWaitError.seconds + 5` inside
  the poll round, so one chat's long flood wait holds every polled chat.
- R04/R08: `recap_loop` sleeps to the next `RECAP_HOUR` first; a process
  that starts a moment after 10:00 Moscow (a deploy, a crash restart at that
  minute) skips that day's recap, since `_sleep_until_recap` moves a target
  in the past to tomorrow and nothing sends the missed one.
- R08: `deploy.sh` runs the gate with the VPS's default Python; CI pins
  `UV_PYTHON=3.13`.
