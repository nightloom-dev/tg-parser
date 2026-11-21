# I1 — integration of the night's fixes: core and delivery

Scope covered: `git diff f15ce2c..8f71055` of `src/tgparser/core/`,
`src/tgparser/delivery/`, `src/tgparser/__main__.py`, `scripts/replay.py`,
`test_pipeline.py`, read in context (the changed functions whole, and their
callers): `store.py` (schema, `_profiles`/`_parsed`, `payments_*`,
`payment_close`, `pay`, `_hears`, `order_by_hash`, `recent_orders`,
`prune_seen`), `billing.py` whole, `outbox.py` whole, `telegram.py`
(`_send_row`, `_post_to`, `alert`, `_tell`/`_tell_later`, `_lost`, `_stuck`,
`_nobody_subscribed`, `outbox_loop`, `cb_pitch`, `_admin_only`, `cmd_user`,
the middlewares), `account.py` (`Pace`, `_kept_from`, `/pause`, `/stop`,
`/paysupport`), `llm.py` (`_json_call`, `parse`, `_word`, `_flag`, `_reason`,
`_verdict`, `tier`), `niches.clean`, `dedup.py`, `pipeline.py` (`_collapse`,
`_publish`, `_handle`, `stage_2_outcome`), `notify.py`, `__main__.py`
(`_only_one`, `_polling`, `serve`, `until_stopped`), `heartbeat.py` against
the outbox and shutdown, the new texts in both languages, the docs for the
new settings. Reviewed at `8f71055` (W2-3 and W2-4 included); scratch runs
against a `git archive` of that commit and of `f15ce2c`.

Not covered: `sources/` beyond the schema of `tg_joins` and the callers of
`notify.alert`; `scripts/deploy.sh`, `backup.py` and the unit (ops reviewer);
the docs read only for the settings and behaviours listed under "Checked".

## Findings

### I1-001 [P2] Stage 2 now drops answers it used to read: `is_order: 1` is no verdict, and `reject: "n/a"`, `"-"`, `"no"`, `0` turn an order away
- **Where:** `src/tgparser/core/llm.py:1195` (`_flag`), `:1177` (`_word`), `:1209` (`_reason`) — commit 362e1b7 (R05-001)
- **Category:** correctness
- **What:** `_flag` accepts only a bool or the strings "true"/"false". The
  old check was `is_order in (True, False, "true", "false")`, which in Python
  also took `1` and `0`; `_flag(1)` is now None, so `_verdict` says
  "no is_order", every try fails, and the post is set aside as no verdict
  (retried every 6 h for the week, then `unparsed`). Each such answer from a
  model in front of the chain's last also counts as its refusal
  (`no_json` → `_refused`): three in a row set that model aside like one
  that is down, which moves stage 2 onto the reserve and alerts the admins.
  Separately, the fail-closed `_reason` reads any non-empty word as a reason:
  `"n/a"` → `n_a`, `"-"` and `0` → `unknown`, `"no"`, `"нет"`,
  `"none of the above"` → a reason of that name, each turning away a post
  the model meant as a clean order (old code: let through).
- **Scenario:** a free model of the parse chain writes booleans as 1/0, or
  writes `"reject": "N/A"` for a clean order → orders vanish into
  `unparsed`/`rej:n_a` and the model is paused. The prompt asks for `null`,
  so it takes a model that drifts; nothing in the eval set pins these
  shapes.
- **Evidence:** `/tmp/claude-0/-home-user-tg-parser/07046903-e027-55b9-ab42-9bbcb2d5205c/scratchpad/i1/s/gate.py`
  (a fake provider answering one clean order with one field changed), run
  on both trees:
  ```
  case               f15ce2c              8f71055
  is_order 1         (None, 1, 'b')        raised JSONDecodeError after 3 call(s)
  is_order 'True'    raised (3 calls)      (None, True, 'b')
  reject '-'         (None, True, 'b')     ('unknown', True, 'b')
  reject 'n/a'       (None, True, 'b')     ('n_a', True, 'b')
  reject 0           (None, True, 'b')     ('unknown', True, 'b')
  reject 'no'        (None, True, 'b')     ('no', True, 'b')
  ```
  And `scratchpad/i1/s/chain.py` — chain `nim:free-model openrouter:paid-model`,
  the free model writing `"is_order": 1`, four clean orders:
  ```
  f15ce2c  calls: free ×4                         paused: []
  8f71055  calls: free, paid, free, paid, free,   paused: ['nim:free-model']
                  paid, paid
  ```
  Every post now costs a paid call, and after three the free model is set
  aside as down: stage 2 runs on the reserve (and the reserve's alert
  follows in production).
- **Fix:** `_flag`: take an int 1/0 as True/False (not other numbers).
  `_word`/`_reason`: read the usual "no value" spellings as None — `n/a`,
  `na`, `-`, `no`, `нет`, `0`, `none_of_the_above` — and keep fail-closed
  for real words. Add these shapes to `tests/test_llm.py`. Effort: S.
- **Confidence:** reproduced (the code path); plausible (that a model in the
  chain writes them).

### I1-002 [P2] The late re-reads run, one by one, before any open invoice is read: a few accounts or a slow Heleket hold every real payment behind them
- **Where:** `src/tgparser/delivery/billing.py:300` (`check`), `:422` (`_check_late`); `store.late_payments` — commits 0e85c7f (LATE_POLL) × 5ef5f8a (OPEN_MOST)
- **Category:** reliability / performance
- **What:** every LATE_POLL, `check` first re-reads every invoice closed
  `expired` in the last GIVE_UP (two days), sequentially, each a fresh
  `aiohttp.ClientSession` with a 30 s timeout, and only then reads the open
  invoices, ends plans and runs `_watch_reads`. OPEN_MOST caps the invoices
  open at once (3 within an hour) but not the invoices made: one account
  tapping terms keeps 3 an hour, 144 expired ones in two days, all re-read
  every 10 minutes. OPEN_MOST's own comment names the harm ("a few accounts
  doing it would hold a real payment's settling up behind theirs"); the late
  pass brings it back. At normal volume every unpaid invoice of two days is
  in the pass too, and a Heleket that answers slowly or times out makes the
  pass minutes to hours long, during which nothing settles, no plan ends and
  the "statuses unread" alert is never reached.
- **Scenario:** an account opens 3 invoices an hour for two days (or 200
  users each open one and leave it); a user pays; the next pass reads 144
  expired invoices first: ~72 s at 0.5 s a call, ~72 min if Heleket times
  out. Ten such accounts: the late pass outlasts LATE_POLL and runs again
  each time, and real payments settle once per pass rather than every 30 s.
- **Evidence:** `/tmp/claude-0/-home-user-tg-parser/07046903-e027-55b9-ab42-9bbcb2d5205c/scratchpad/i1/s/late.py`:
  ```
  provider calls in one pass: 145 - the real payment's read came at position 145
  at 0.5 s a call, it waits 72 s; at the 30 s timeout, 72 min
  ```
- **Fix:** read the open invoices (and end plans) first; give the late pass
  a budget per check (e.g. the 20 least recently re-read, or a time limit)
  and remember where it stopped; one ClientSession per pass; count a late
  read that fails like an open one for `_watch_reads`, or at least never let
  it delay that. Effort: S–M.
- **Confidence:** reproduced (ordering and call count; the timings are
  arithmetic on the configured timeout).

### I1-003 [P3] With nobody set up, a card whose «nobody to send to» alert reached no admin calls Telegram again for every next card
- **Where:** `src/tgparser/delivery/telegram.py:2142` (`_nobody_subscribed`) — W2-4 (131adcf)
- **Category:** reliability
- **What:** the once-a-day mark is now given back when `alert` reached no
  admin, so every following order with no reader awaits a full `alert` again
  (each admin, each `send_message`). When the admins are unreachable because
  Telegram is down, each `deliver` waits out the network timeout per admin
  inside that post's task; when the only admin never pressed /start, every
  order costs a refused Bot API call.
- **Scenario:** before launch (no user set up), ADMIN_IDS holds an id that
  never opened the bot → every order makes a doomed `sendMessage`; with
  Telegram unreachable, every order's `_complete` hangs ~60 s per admin.
- **Evidence:** `if not await alert(...): _unsent_told = None` and the only
  caller `deliver` → `elif not store.active_users() and not store.active_groups(): await _nobody_subscribed()`.
- **Fix:** keep it with `_tell` (owed, retried every ALERT_AGAIN from its own
  task) instead of retrying per card. Effort: S.
- **Confidence:** high

### I1-004 [P3] The `tg_joins` quota starts empty on the first start after the upgrade
- **Where:** `src/tgparser/sources/telegram/store.py` (`tg_joins`, `joins_today`) — 71d9b1e (R06-009)
- **Category:** correctness (schema on a live database)
- **What:** the old quota counted `sources.added_at` of the last 24 h; the
  new one counts only `tg_joins`, created empty. Joins made in the day before
  the deploy are forgotten, so the account may join up to three more chats
  that day — the ban risk the quota is for. Everything else of the schema
  upgraded cleanly (see "Checked").
- **Fix:** when the table is created, seed it from `sources` rows with
  `mode='live' AND added_at > now - 86400`. Effort: S.
- **Confidence:** high

### I1-005 [P3] A reason the model writes as a sentence becomes a counter of its own in `/stats`
- **Where:** `src/tgparser/core/llm.py:1222` (`_reason`), `pipeline._handle` (`rej:{reason}`) — 362e1b7
- **Category:** ux
- **What:** any word up to 40 characters is a reason now, counted as
  `rej:<it>`; a model that explains itself ("self_promo_because_the_author…",
  "this_is_an_advertisement…") makes a new `stats` kind per wording, and
  `/stats` lists each. Safe for HTML (only `\w` survives), but noisy, and it
  hides which known reason it was.
- **Fix:** map a prefix that starts with a known reason to it
  (`self_promo_because…` → `self_promo`); fold the rest into `rej:other` and
  keep the word in the journal only. Effort: S.
- **Confidence:** high

### I1-006 [P3] «Отписал» reads every delivery of the order on each tap
- **Where:** `src/tgparser/delivery/telegram.py` (`cb_pitch`, the new ownership check) — 2642c4e (R02-005)
- **Category:** performance
- **What:** `any(... for d in store.list_deliveries(order_id))` loads one row
  per reader of the order to find one `(order_id, chat_id)` that the
  primary key answers directly; at 10k readers each tap reads 10k rows on
  the loop that sends the cards.
- **Fix:** `SELECT 1 FROM deliveries WHERE order_id=? AND chat_id=? AND message_id=?`. Effort: S.
- **Confidence:** high

### I1-007 [P3] A broadcast whose last row was held aside (write refused) is reported only when some other row settles
- **Where:** `src/tgparser/delivery/outbox.py:339` (`_write_down`) — 1e7bcd8 (R03-001)
- **Category:** reliability
- **What:** `_one` returns early on `Unwritten` without `on_settled`, and
  `_write_down` never calls it when the write later goes; `_settled()` then
  runs only with the next row of any batch, or at the next start. With the
  outbox otherwise empty, the admin who sent `/broadcast` waits for the next
  card to hear the report.
- **Fix:** call `on_settled` for each row `_write_down` completes. Effort: S.
- **Confidence:** high

### I1-008 [P3] One alert Telegram refuses for good holds every later alert of that source behind it
- **Where:** `src/tgparser/core/notify.py:70` (`Owed.tell`), `src/tgparser/delivery/telegram.py:1960` (`_tell`) — e0cfe71 (R07-005), W2-4
- **Category:** reliability
- **What:** both keep what reached no admin at the head of the list and
  stop at the first that fails, so a text Telegram will never take — over
  4096 characters, or HTML it cannot parse — fails on every try, and no
  alert of that source queued after it is ever sent until a restart. The
  sources' texts are escaped, so the realistic trigger is length: the mail
  adapter's "forum topics not accepted" alert lists one line per DKIM
  signer seen that day (`sources/mail/adapter.py:933`), unbounded. Before
  e0cfe71 such an alert was logged and lost, and the next one went out.
- **Fix:** have `alert` tell "refused for good" (TelegramBadRequest) from
  "not delivered"; drop or shorten a refused text instead of keeping it;
  clip owed texts to 4096. Effort: S.
- **Confidence:** high (reading); the trigger needs ~100 signer domains in a day.

### I1-009 [P3] `store.pay` still says a payment it refuses "stays open, in front of the admins"
- **Where:** `src/tgparser/core/store.py:1370`, `:1374` — a18f911 (R01-004)
- **Category:** docs
- **What:** since a18f911 `billing._check_payment` closes such a payment
  `failed`, tells the payer and alerts the admins; the comments describe the
  old behaviour, and a reader of `pay` alone would expect it to be read
  again every pass.
- **Fix:** reword both comments to point at `billing._trouble`. Effort: S.
- **Confidence:** high

## Checked and found sound

- **Schema on a live database.** Built a database with `f15ce2c`'s code
  (40 users, a stopped and a paused one, open/expired payments with invoices,
  orders with author/budget, outbox rows, deliveries, user_days, a Telegram
  source), then opened it with `8f71055`'s: `_only_one` took the lock,
  `connect` + every `install()` ran, `user_days_day` and `tg_joins` were
  created, the four `sources` columns added, `active_users`, `user_counts`,
  `all_user_numbers`, `cohorts`, `recent_orders` (new `pay`/`company`),
  `order_by_hash(..., author)`, `late_payments`, `payments_open` and a live
  `billing.check` with a fake provider all ran; both expired invoices were
  re-read and settled once, the stopped payer's stop lifted
  (`scratchpad/i1/mkold.py`, `opennew.py`). `user_days` and `payments` have
  had their current shape since they were created, so the index in SCHEMA
  cannot meet an older table.
- **Billing, settling twice.** `pay` and `payment_close` both guard on
  `status IN ('open', 'expired' if late)` inside one transaction; a late
  read after a settle finds the row `paid` and closes nothing; `_trouble`
  after a refused `settle` closes only what is still open/expired, so no
  plan is given twice and no alert doubles. `payments_open` counts only
  `open` rows of the last LIFETIME; failed creations are closed `failed`.
  `_watch_reads` resets on a clean pass. `_hears` runs inside `pay`'s
  transaction before the notice is drawn, so the «Включить ленту» button
  matches the state.
- **Outbox hold-aside.** A refused write holds every send (`hold`) until
  `_write_down` succeeds; `_refused` is skipped while a flood-wait hold runs,
  and the write is tried first when it ends; the held rows are excluded from
  `outbox_due`; `outbox_loop` carries them into a new sender; `_land` tries
  them once more and logs what will be resent. `record_delivery` is
  `INSERT OR REPLACE`, so the retried write cannot fail for a duplicate.
- **Shutdown.** `until_stopped` waits for every cancelled job;
  `_polling` uses `stop_polling` (aiogram 3.30 has `_handle_update_tasks`);
  the bot session is closed after all jobs including the heartbeat.
  `_only_one` skips `:memory:`, resolves a relative path against the same
  cwd as the database, and is released by the kernel on any exit.
- **Pace** runs after the language middleware (texts in the user's
  language), before `Gate`; admins and group chats are exempt; callbacks
  with an inaccessible message still have `.chat`. **`_parsed`**: no code
  path writes into a Settings object that `active_users` returned
  (`apply`/`_change` work on `store.user`'s fresh copies; `wanted` builds a
  new object). **`_kept`** key covers plan, active profiles and places.
- **Dedup.** `order_by_hash` with an author keeps folding unknown and
  other-platform authors; `apart` compares the stored, normalised client
  with the normalised new one; orders are kept for the longer of the two
  windows (`prune_seen`).
- **`notify.alert` → bool.** Every caller either ignores the result or uses
  it as intended; `billing.alert`'s stub returns None, unused.
- **Texts.** Every new user text exists in both files; no long dash in a
  string the bot sends (only in comments/docstrings); new interpolations of
  provider or model text are escaped (`payments_unread`, `payment_trouble`,
  `_stuck`, `_lost`) or reduced to `\w` (reasons).
- **Heartbeat vs the outbox.** Held-aside rows stay due and the sender
  sends nothing while they are held, so a refused write longer than
  OUTBOX_LATE withholds the beat, as intended; plan-delayed rows are not
  due; DRY_RUN updates `sent_at`. A sender restarted after a crash starts
  with an empty `sent_at` and falls back to the heartbeat's start time, so
  one beat in the 5 s restart window may be withheld (harmless).
- **Docs.** `DEDUP_HASH_WINDOW`, `MAIL_FORUM_DKIM`, `HEARTBEAT_URL` are in
  `.env.example` and their docs; OPEN_MOST, LATE_POLL, UNREAD (billing.md),
  PACE_*, WRITE_AGAIN, ANSWER_GRACE, STOP_GRACE, ALERT_AGAIN (bot.md),
  KEPT_FRESH, `no_niche`/`unknown` (stats.md, llm.md, pipeline.md) are
  described; billing.md's settling paragraph matches `check` as merged.
  One stale comment in code (I1-009).
- **Merges.** `git show --cc` of every merge commit since `f15ce2c` touches
  this scope in one hunk only (`texts_en.BANNED` beside the new
  `TOO_FAST`), resolved correctly. The self-check at `8f71055` passes.

## Questions for the owner

- Should a reason the code does not know turn a post away (the fix's
  choice), or should only the seven known reasons, with "n/a"-like values
  read as none? I1-001 is the cost of the first.

## Noticed outside my scope

- `replay.db` is tracked in git (since 7e2efa6) while `scripts/replay.py`
  writes into it by default — R08/R10.
